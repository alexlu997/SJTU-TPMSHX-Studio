"""Reference inputs and exact comparisons for the portable gas matrix."""
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from test_engine import NATIVE, field_digest
from tm1.applications.recovery import resume_run
from tm1.applications.worker.query import normalize_config, resolve_inlet_flow, suggest_grid_from_config
from tm1.compute import compute
from tm1.data_types.compute_config import ComputeConfig
from tm1.file_io.case_io import load_case
from tm1.file_io.metrics_io import load_metrics
from tm1.file_io.result_io import load_result
from tm1.physical_models.catalog import resolve_model
from tm1.run_control.module_ports import RunControl

PAIRS = ('sco2-sco2', 'sco2-water', 'water-sco2', 'air-sco2', 'sco2-air',
         'co2-co2', 'co2-air', 'air-co2', 'co2-water', 'water-co2', 'co2-sco2', 'sco2-co2')
CONTROL = RunControl(cpu_threads=1, native_library=NATIVE, native_table_directory='')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')


def phase_vectors():
    # Only the reference interpreter creates these inputs.
    import CoolProp
    import CoolProp.CoolProp as cp

    return dict(version=CoolProp.__version__, provider='CoolProp.CoolProp.PropsSI / HEOS::CO2',
                critical=[cp.PropsSI('Tcrit', 'CO2'), cp.PropsSI('Pcrit', 'CO2')],
                saturated_liquid=[280., cp.PropsSI('P', 'T', 280., 'Q', 0., 'CO2')])


def fixture(dim, pair, mass='', recommended=False, *, full_face=False):
    index = PAIRS.index(pair)
    doc = read(Path(__file__).resolve().parents[1]/'fixtures/templates.json')[dim-2]['config']
    top = 'Diamond' if index in (2, 4, 6, 8, 10) else 'Gyroid'
    doc['geometry'].update(L_dom_m=.06, H_dom_m=.03, Lz_m=.03, L_cell_mm=7., t_wall_mm=.6, tpms=top)
    doc['solver'].update(Nx=8, Ny=6, Nz=3 if dim == 3 else 1, max_outer_ltne=100,
                         max_iter_simple=5000, outer_tol_K=.001)
    for side, fluid in zip('AB', pair.split('-'), strict=True):
        p = {'air': 2e5, 'water': 2e6, 'sco2': 12e6, 'co2': 8e6 if side == 'A' else 5e6}[fluid]
        u = {'air': 8., 'water': .1, 'sco2': .3, 'co2': .35}[fluid]
        doc['fluid_'+side].update(type=fluid, u_mps=u, T_in_K=350. if side == 'A' else 320., P_in_Pa=p)
        partial = index in (1, 2, 3, 4, 10)
        direction = 0 if side == 'A' else 3
        if partial and dim == 3:
            direction = (4 if index % 2 else 5) if side == 'A' else (1 if index % 2 else 2)
        span = .03 if direction < 2 else .06
        width = span/2 if partial and not full_face else span
        port = dict(dir=direction, in_ctr=span/2, in_w=width, out_ctr=span/2, out_w=width)
        if partial and dim == 3 and not full_face:
            port.update(in_z_ctr=.015, in_z_w=.015, out_z_ctr=.015, out_z_w=.015)
        doc['bc_'+side] = port
    cfg = (suggest_grid_from_config if recommended else normalize_config)(doc, hx=True)['config']
    if mass:
        flow = resolve_inlet_flow(cfg, True, hx=True)
        for side in mass:
            cfg['fluid_'+side].update(mass_flow_kg_s=flow[f'mass_flow_{side}_kg_s'], u_mps=.12345)
    return cfg


def compare_arrays(label, actual, expected):
    assert actual.keys() == expected.keys(), (label, actual.keys(), expected.keys())
    raw = {}
    for name, value in expected.items():
        a, b = np.asarray(actual[name]), np.asarray(value)
        assert a.shape == b.shape and a.dtype == b.dtype, (label, name, a.shape, b.shape, a.dtype, b.dtype)
        assert not a.dtype.hasobject
        if a.tobytes() != b.tobytes():
            index = next(i for i, (x, y) in enumerate(zip(a.tobytes(), b.tobytes(), strict=True)) if x != y)
            maximum = np.nanmax(np.abs(a.astype(float)-b.astype(float))) if a.dtype.kind in 'fiu' else None
            raise AssertionError((label, name, 'first byte', index, 'max abs', maximum))
        raw[name] = [a.dtype.str, a.shape, sha256(a.tobytes()).hexdigest()]
    return raw


def compare_result(saved, report, direct, metrics):
    arrays = {}
    for name, first, second in [
        ('grid', saved.grid, direct.grid), ('fields', saved.fields, direct.fields),
        ('design', saved.metadata['design_fields'], direct.metadata['design_fields']),
    ]:
        arrays[name] = compare_arrays(name, first, second)
    assert direct.run_status == saved.run_status
    assert metrics.metrics == report.metrics
    for key, expected in metrics.qualification.items():
        if key != 'source_result_id':
            assert report.qualification[key] == expected, key
    return arrays


def compare_job(folder, cfg, row, checkpoint=None, replay=None):
    actual_case = load_case(folder/'case.h5')
    saved = load_result(folder/'results.h5')
    report = load_metrics(folder/'metrics.json')
    assert report.source_result_id == saved.result_id and saved.case_id == actual_case.case_id
    direct_case, direct, metrics = compute(ComputeConfig.from_dict(cfg), case_id='reference', control=CONTROL)
    row['arrays'] = compare_result(saved, report, direct, metrics)
    if checkpoint:
        _, resumed, performance = resume_run(checkpoint, replay, control=CONTROL)
        assert compare_result(saved, report, resumed, performance) == row['arrays']
        row['directResume'] = True
    assert actual_case.config_snapshot == direct_case.config_snapshot
    assert actual_case.model_refs == direct_case.model_refs
    roles = actual_case.metadata['model_roles']
    record = saved.metadata['execution_record']
    e = saved.metadata['calibration_evidence']
    assert e == direct.metadata['calibration_evidence'] and e['stage'] == 'solved'
    assert e['policy_id'] == 'desktop_hx_v1' and e['overall']['status'] == 'extrapolated'
    row['calibration'] = e['overall']['evidence_sha256']
    model = suggest_grid_from_config(cfg, hx=True)
    diameter = actual_case.parameters['thermal_geometry']['uniform']['D_h']
    assert model['D_h_m'] == diameter
    row.update(resultId=saved.result_id, digest=field_digest(saved), status=dict(saved.run_status),
               model=model['geometry_model'], diameter=diameter, sides={},
               warnings=list(saved.metadata['diagnostics'].get('warnings_list', ())),
               metrics={k: [v.value, v.spec.unit, v.status] for k, v in report.metrics.items()},
               qualification={k: report.qualification[k]['status'] for k in ('physical', 'applicability', 'design')})
    assert row['model'] == ('co2' if 'co2' in row['pair'].split('-') else 'tpms')
    for side in 'AB':
        fluid = cfg['fluid_'+side]
        props = record['sides'][side]
        assert props['fluid'] == fluid['type'] == resolve_model(actual_case.model_refs[roles['fluid_'+side]]).name
        gas = fluid['type'] in ('sco2', 'co2')
        assert props['energy']['relation'] == ('eos_h_TP' if gas else 'integral_cp_T')
        if gas:
            assert props['energy']['property_provider'] == 'HEOS'
        speed = actual_case.parameters['u_'+side]
        assert speed == direct_case.parameters['u_'+side] == fluid['u_mps']
        row['sides'][side] = dict(fluid=props['fluid'], relation=props['energy']['relation'],
                                  speed=speed, target=fluid['mass_flow_kg_s'],
                                  temperatureRange=[float(fn(saved.fields['T'+side.lower()])) for fn in (np.min, np.max)],
                                  pressureRange=[float(fn(saved.fields['P_report_'+side])) for fn in (np.min, np.max)])
    return saved
