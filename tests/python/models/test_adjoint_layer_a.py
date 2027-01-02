"""Check the discrete adjoint against fresh nonlinear solves on each side of a step."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import product
import json
import os
from pathlib import Path

import numpy as np
import pytest

from tests.python.worker.test_desktop_hx_matrix import cfg, control
from tm1.compute import compute
from tm1.cpp_interface import extensions
from tm1.preprocess.api import prepare_inlet_mass_capacities
from tm1.solvers.adjoint import FIELDS, METRICS, adjoint, adjoint_capabilities, cancel_token, prepare_adjoint

MODES = ((2, True), (3, False), (3, True))
FLUIDS = ('air', 'water')
MATRIX = list(product(MODES, FLUIDS, FLUIDS, (False, True), (False, True), ('UU', 'mm', 'Um', 'mU'), (False, True)))
COMBO = dict(id='combined', weights={'Q_adv_A': 1e-3, 'dP_B': -2e-4, 'T_out_A': 0.05}, unit='1')
OBJECTIVES = (*METRICS, COMBO)
NAMES = (*METRICS, 'combined')


@pytest.fixture(scope='module')
def evidence():
    records = []
    yield records
    if path := os.getenv('TPMSHX_ADJOINT_FD_TABLE'):
        Path(path).write_text(json.dumps(dict(steps=STEPS, cases=records), allow_nan=False), encoding='utf-8')


def config_for(mode, a, b, partial, mass, graded):
    dim = mode[0]
    c = cfg(dim, a, b, layout=('XY' if dim == 2 else 'XYZ') if graded else '')
    c = replace(c, solver=replace(c.solver, Nx=3, Ny=4, Nz=2 if dim == 3 else 1))
    c = replace(c, **{'fluid_' + side: replace(getattr(c, 'fluid_' + side),
                                              P_in_Pa=2e5 if fluid == 'water' else 6e5,
                                              u_mps=0.045 if fluid == 'water' else 8.0)
                      for side, fluid in zip('AB', (a, b), strict=True)})
    if partial:
        width = 0.015 if dim == 2 else 0.017
        c = replace(c, bc_A=replace(c.bc_A, in_w=width, in_ctr=width / 2, out_w=width, out_ctr=0.03 - width / 2))
    if mass != 'UU':
        caps = prepare_inlet_mass_capacities(c)
        c = replace(c, **{
            'fluid_' + label: replace(side, mass_flow_kg_s=side.u_mps * caps[label])
            for label, side, kind in zip('AB', (c.fluid_A, c.fluid_B), mass, strict=True) if kind == 'm'
        })
    return c


def make_case(mode, a, b, nonuniform, partial, mass, graded):
    c = config_for(mode, a, b, partial, mass, graded)
    case = prepare_adjoint(c, second_order_upwind=mode[1])
    if not nonuniform:
        return case
    data = case.prepared
    widths = tuple(w.copy() for w in data['widths'])
    widths[0][:] *= [0.85, 1.0, 1.15]
    if mode[0] == 2:
        sides = []
        for side in data['sides']:
            direction = side['direction']
            axis = direction // 2
            stream = widths[axis][::-1].copy() if direction % 2 else widths[axis]
            sides.append(dict(side, axes=(widths[1 - axis], stream)))
        data = dict(data, sides=tuple(sides))
    else:
        axes = tuple(dict(ax, widths=tuple(widths[d] for d in side['solver_axes']))
                     for ax, side in zip(data['axes'], data['sides'], strict=True))
        data = dict(data, axes=axes)
    return replace(case, prepared=dict(data, widths=widths, adjoint_source='test_perturbation_v1', adjoint_fields={}))


STEPS = (1e-3, 3e-4, 1e-4, 3e-5, 1e-5, 3e-6, 1e-6)


def directions(r, mode):
    # Preserve reflection symmetry on a uniform volume. Exercise each side scale independently below.
    rng = np.random.default_rng(431)
    for where in ('random', 'port', 'interior'):
        direction = {}
        for key, arr in sorted(r['fields'].items()):
            if key.startswith('scale_K'):
                delta = np.full_like(arr, rng.uniform(0.5, 1.0))
            elif where == 'random':
                delta = rng.uniform(-1, 1, arr.shape)
            else:
                delta = np.zeros_like(arr)
                delta[(0, 0) if where == 'port' else (1, 2)] = rng.uniform(-1, 1)
            if arr.ndim == 3 and not mode[-1]:
                delta[:, :, 1] = delta[:, :, 0]
            if key in ('K', 'cF', 'scale_F_A', 'scale_F_B'):
                delta = (1.0 if key == 'K' else -1.0) * (0.12 * np.abs(delta))
            elif key in ('eps_A', 'eps_B'):
                delta *= 0.08
            elif key.startswith(('Dh', 'A0')):
                delta = (-1.0 if key.startswith('Dh') else 1.0) * (np.abs(delta) + (delta != 0))
            direction[key] = delta * arr
        shift = tuple(r['diagnostics']['u_in_' + side] * (rng.uniform(-0.5, -0.2) if where == 'random' else 0.0)
                      for side in 'AB')
        yield where, direction, shift


def scan(case, base, direction, shift, steps=STEPS):
    def project(name):
        g = base['gradients'][name]
        total = sum(np.sum(g['d_' + key if key.startswith('scale_') else key] * value)
                    for key, value in direction.items())
        return total + np.dot(base['partial_u_in'][name], shift)

    replay = [base['diagnostics']['replay_defect']]

    def value(h):
        fields = {key: base['fields'][key] + h * v for key, v in direction.items()}
        result = case._test_perturb(fields, u_shift=tuple(h * x for x in shift), objectives=OBJECTIVES)
        assert result['status'] == 'ok', (result['status'], result['reason'])
        assert result['source'] == 'test_perturbation_v1' and not result['gradients']
        replay.append(result['diagnostics']['replay_defect'])
        return np.array([result['values'][name] for name in NAMES]), result['diagnostics']

    ad = np.array([project(name) for name in NAMES])
    fd, same, raw = [], [], []
    for h in steps:
        plus, fp = value(h)
        minus, fm = value(-h)
        fd.append((plus - minus) / (2 * h))
        same.append(fp['active_fingerprint'] == fm['active_fingerprint'] == base['diagnostics']['active_fingerprint'])
        raw.append(fp['branch_fingerprint'] == fm['branch_fingerprint'] == base['diagnostics']['branch_fingerprint'])
    assert max(replay) <= 1e-10
    return ad, np.array(fd), same, raw, max(replay)


def isolated(base):
    rng = np.random.default_rng(540)
    for key, arr in sorted(base['fields'].items()):
        for where in ('random', 'port', 'interior'):
            if key.startswith('scale_K'):
                if where != 'random':
                    continue
                delta = np.ones_like(arr)
            elif where == 'random':
                delta = rng.uniform(0.5, 1, arr.shape)
            else:
                delta = np.zeros_like(arr)
                loc = (0, 0) if where == 'port' else (1, 2)
                delta[loc if arr.ndim == 2 else loc + (0,)] = 1.
            name = 'dP_B' if key in ('eps_B', 'scale_K_B', 'scale_F_B') else (
                   'dP_A' if key in ('eps_A', 'scale_K_A', 'scale_F_A', 'K', 'cF') else 'Q_adv_A')
            yield key, where, {key: delta * arr}, (0., 0.), name
    for j, side in enumerate('AB'):
        shift = [0., 0.]
        shift[j] = base['diagnostics']['u_in_' + side]
        yield 'u_in_' + side, 'scalar', {}, shift, 'dP_' + side


def plateau(fd, same):
    """Select the first adjacent pair with a stable active set and a relative FD gap below 5e-7."""
    for i, (a, b) in enumerate(zip(fd[:-1], fd[1:], strict=True)):
        if not same[i] or not same[i + 1] or max(abs(a), abs(b)) == 0.0:
            continue
        gap = abs(a - b) / max(abs(a), abs(b))
        if gap < 5e-7:
            ratio = STEPS[i] / STEPS[i + 1]
            return i, b + (b - a) / (ratio * ratio - 1.0), gap
    raise AssertionError(f'No stable adjacent FD steps in {fd} with active matches {same}')


def verify(case, base, key, where, direction, shift, names=NAMES):
    ad, fd, same, raw, replay = scan(case, base, direction, shift)
    records = []
    for name in names:
        k = NAMES.index(name)
        column = fd[:, k]
        i, estimate, gap = plateau(column, same)
        error = abs(ad[k] - estimate) / max(abs(ad[k]), abs(estimate))
        assert error < 1e-6, (key, where, name, error, ad[k], column, same)
        records.append(dict(name=name, ad=ad[k], fd=column.tolist(), step=i, estimate=estimate, gap=gap, error=error))
    return dict(field=key, where=where, active=same, raw=raw, replay=replay, results=records)


def solve_checked(case):
    base = case.solve(OBJECTIVES, options={'return_fields': True})
    assert base['abi'] == 2 and base['status'] == 'ok', (base['reason'], base['diagnostics'])
    diag = base['diagnostics']
    assert diag['replay_defect'] <= 1e-10 and diag['linear_residual'] <= 1e-10
    assert diag['backsolves'] > len(NAMES) and diag['lu_peak_bytes'] > 0
    assert diag['sou'] == case.controls['second_order_upwind']
    assert not diag['pressure_clipped']
    assert set(base['gradients']) == set(NAMES)
    assert set(base['partial_reference']) == set(NAMES)
    for row in base['gradients'].values():
        assert set(row) == {*FIELDS, 'd_scale_F_A', 'd_scale_F_B', 'd_scale_K_A', 'd_scale_K_B'}
        for arr in row.values():
            assert arr.shape == base['shape'] and arr.dtype == np.float64 and arr.flags.c_contiguous
            assert arr.flags.owndata and np.isfinite(arr).all()
    return base


def check_case(index):
    args = MATRIX[index]
    case = make_case(*args)
    base = solve_checked(case)
    sweeps = [verify(case, base, 'joint', where, direction, shift)
              for where, direction, shift in directions(base, args)]
    return dict(index=index, args=args, diagnostics=base['diagnostics'], sweeps=sweeps)


def check_isolated(mode):
    case = make_case(mode, 'air', 'air', True, False, 'mm', True)
    base = solve_checked(case)
    sweeps = [verify(case, base, key, where, direction, shift, [name])
              for key, where, direction, shift, name in isolated(base)]
    return dict(index='isolated', args=mode, diagnostics=base['diagnostics'], sweeps=sweeps)


def test_layer_a_matrix(evidence):
    # Run the release matrix on demand. Keep mixed fluids and all three schemes in the daily subset.
    release = os.getenv('TPMSHX_ADJOINT_MATRIX') == '1'
    indices = range(len(MATRIX)) if release else (0, 45, 83, 127, 139, 180, 222, 230, 276, 305, 335, 375)
    workers = int(os.getenv('TPMSHX_ADJOINT_WORKERS', '1'))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(check_case, indices))
        rows.extend(pool.map(check_isolated, MODES if release else MODES[:1]))
    assert {row['diagnostics']['strict'] for row in rows} == {0, 1}
    evidence.extend(rows)


@pytest.mark.parametrize('mode', MODES)
def test_water_length_structural_zero(mode, evidence):
    case = make_case(mode, 'water', 'water', True, True, 'mU', True)
    r = solve_checked(case)
    ad, fd, same, raw, replay = scan(case, r, {'L': r['fields']['L']}, (0., 0.))
    assert np.all(ad == 0.)
    scales = [abs(r['values'][k]) for k in NAMES]
    assert np.max(np.abs(fd) / scales) <= 1e-10
    evidence.append(dict(index='zero', args=mode, diagnostics=r['diagnostics'], sweeps=[
        dict(field='L', where='uniform', active=same, raw=raw, replay=replay, results=[
            dict(name=name, ad=ad[i], fd=fd[:, i].tolist(), error=np.max(abs(fd[:, i])) / scales[i])
            for i, name in enumerate(NAMES)])]))


@pytest.mark.parametrize('dim,direction', [(d, axis) for d in (2, 3) for axis in range(2 * d)])
def test_axis_permutations(dim, direction, evidence):
    c = config_for((dim, True), 'air', 'water', False, 'UU', True)
    c = replace(c, geometry=replace(c.geometry, L_dom_m=0.03), bc_A=replace(c.bc_A, dir=direction),
                bc_B=replace(c.bc_B, dir=(direction + 2) % (2 * dim), in_w=0.03, in_ctr=0.015,
                             out_w=0.03, out_ctr=0.015))
    case = prepare_adjoint(c)
    base = solve_checked(case)
    where, design, shift = next(directions(base, (True,)))
    row = verify(case, base, 'axes', where, design, shift)
    evidence.append(dict(index='axis', args=(dim, direction), diagnostics=base['diagnostics'], sweeps=[row]))


def solver_module():
    return extensions.load('solver', os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION')).module


def test_adjoint_capabilities(monkeypatch):
    module = solver_module()
    caps = adjoint_capabilities()
    assert caps == extensions.adjoint_capabilities(os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    assert caps['interface_version'] == module.ADJOINT_INTERFACE_VERSION == 2
    assert callable(module.adjoint_v2)
    assert caps['dimensions'] == (2, 3) and caps['fluids'] == (*FLUIDS, 'sco2', 'co2')
    assert caps['energy_models'] == ('integral_cp_T', 'eos_h_TP')
    assert caps['preconditioners'] == ('frozen', 'continuity_shift')
    assert caps['objectives'] == METRICS and caps['supports_cancel'] is True
    assert caps['limits'] == dict(max_cells=3456, max_flow_dof_per_side=14000, max_total_dof=38000,
                                 memory_bytes=2 << 30)
    caps['limits']['max_cells'] = 0
    native = module.adjoint_capabilities()
    assert native == adjoint_capabilities() and native['limits']['max_cells'] == 3456
    for version in (1, True, 2.0):
        monkeypatch.setattr(module, 'adjoint_capabilities', lambda: dict(native, interface_version=version))
        with pytest.raises(RuntimeError, match='interface'):
            extensions.require_adjoint_capability()
        assert not adjoint_capabilities()['fluids']


@pytest.mark.parametrize('missing', ['adjoint_capabilities', 'adjoint_v2', 'AdjointCancel', 'ADJOINT_INTERFACE_VERSION'])
def test_incompatible_solver_disables_adjoint(monkeypatch, missing, tmp_path):
    module = solver_module()
    if missing == 'ADJOINT_INTERFACE_VERSION':
        monkeypatch.setattr(module, missing, 1)
    else:
        monkeypatch.delattr(module, missing)
    with pytest.raises(RuntimeError, match='ADJOINT_INTERFACE_VERSION=.*expected 2'):
        prepare_adjoint(cfg())
    for caps in (adjoint_capabilities(), extensions.adjoint_capabilities(tmp_path / 'missing.pyd')):
        assert caps['interface_version'] is None and caps['reason']
        assert not caps['fluids'] and not caps['objectives'] and not caps['supports_cancel']


@pytest.mark.parametrize('dim', (2, 3))
def test_preconditioner_and_fingerprints(dim):
    c = config_for((dim, True), 'air', 'water', False, 'UU', True)
    case = prepare_adjoint(c, preconditioner='frozen')
    settings = {'preconditioner': 'frozen'}
    r = case.solve(['Q_adv_A'], options=settings)
    assert settings == {'preconditioner': 'frozen'}
    assert r['status'] == 'ok' and r['meta']['preconditioner'] == 'frozen'
    assert r['has_partial_gradient'] is False
    default = case.solve(['Q_adv_A'])
    raw = solver_module().adjoint_v2(case.prepared, case.controls, [dict(id='Q_adv_A', weights={'Q_adv_A': 1.})], {})
    assert default['settings_sha256'] == raw['settings_sha256']
    assert default['primal_id'] == raw['primal_id'] == r['primal_id']
    assert r['values'] == default['values']
    np.testing.assert_array_equal(r['gradients']['Q_adv_A']['K'], default['gradients']['Q_adv_A']['K'])
    meta = json.loads(json.dumps(r['meta']))
    for name in ('branch_fingerprint', 'active_fingerprint'):
        value = r['diagnostics'][name]
        assert isinstance(value, int) and 2**53 < value < 2**64
        assert meta[name + '_str'] == str(value)
    for invalid in ('', 'Frozen', 'shift', 'frozen\0', '\ud800', 0, True, None, b'frozen'):
        with pytest.raises(ValueError, match='preconditioner'):
            case.solve(options={'preconditioner': invalid})
    with pytest.raises(ValueError, match='preconditioner'):
        prepare_adjoint(c, preconditioner='implicit')
    for key in ('benchmark', 'flow_dof_limit', 'total_dof_limit', 'cell_limit'):
        with pytest.raises(ValueError, match='unknown adjoint option'):
            case.solve(options={key: 100000})
    shifted = prepare_adjoint(c, preconditioner='continuity_shift')
    d = r['diagnostics']
    assert d['max_flow_dof_per_side'] == max(d['dof_A'], d['dof_B'])
    assert d['variables'] == d['dof_A'] + d['dof_B'] + 3 * np.prod(r['shape']) + (2 if dim == 2 else 0)
    for result in (shifted.solve(), case.solve(options={'preconditioner': 'continuity_shift'})):
        assert result['status'] == 'unsupported_mode' and 'preconditioner' in result['reason']
        assert not result['gradients'] and not result['partial_u_in'] and not result['partial_reference']
        assert result['has_partial_gradient'] is False


@pytest.mark.parametrize('dim', (2, 3))
@pytest.mark.parametrize('fluids', [('sco2', 'sco2'), ('co2', 'water'), ('air', 'co2')])
def test_true_h_controls(dim, fluids):
    c = cfg(dim, *fluids)
    c = replace(c, solver=replace(c.solver, outer_tol_K=1e-4, mom_tol=1e-5, mass_local_tol=2e-6,
                                 mass_global_tol=3e-6, enthalpy_temperature_tol_K=4e-7,
                                 ltne_enthalpy_coupled_energy_tol=5e-8, ltne_enthalpy_equation_energy_tol=6e-8))
    tol = 5e-12
    case = prepare_adjoint(c, primal_tol=tol)
    original = prepare_adjoint(c, primal_tol=None)
    names = ('outer_tol_K', 'mom_tol', 'mass_local_tol', 'mass_global_tol')
    assert all(case.controls[key] == tol for key in names)
    assert [original.controls[key] for key in names] == [1e-4, 1e-5, 2e-6, 3e-6]
    assert case.controls['energy'] == (2, tol) and 'model_h' not in case.controls
    assert original.controls['energy'] == (2, 4e-7)
    energy = (('ltne_enthalpy_coupled_energy_tol', 'ltne_enthalpy_equation_energy_tol') if dim == 2 else
              ('energy_coupled_tolerance', 'energy_equation_tolerance'))
    assert [case.controls[key] for key in energy] == [tol, tol]
    assert [original.controls[key] for key in energy] == [5e-8, 6e-8]


def real_config(dim, a, b, pressure, mass, temperatures, *, speed=.3, grid=None):
    c = cfg(dim, a, b, layout='XY' if dim == 2 else 'XYZ', top='Diamond' if pressure == 5e6 else 'Gyroid')
    nx, ny, nz = grid or ((8, 6, 1) if dim == 2 else (6, 4, 3))
    solver = replace(c.solver, Nx=nx, Ny=ny, Nz=nz, max_outer_ltne=120,
                     mom_tol=1e-12, mass_local_tol=1e-12, mass_global_tol=1e-12, outer_tol_K=1e-12,
                     enthalpy_temperature_tol_K=1e-10, ltne_enthalpy_coupled_energy_tol=1e-10,
                     ltne_enthalpy_equation_energy_tol=1e-10)
    fluids = {}
    for label, side, temp in zip('AB', (c.fluid_A, c.fluid_B), temperatures, strict=True):
        if side.type in ('sco2', 'co2'):
            side = replace(side, P_in_Pa=pressure, u_mps=speed if label == 'A' else .3)
        elif side.type == 'air' and label == 'A':
            side = replace(side, P_in_Pa=6e5)
        fluids['fluid_' + label] = replace(side, T_in_K=temp)
    c = replace(c, solver=solver, **fluids)
    if mass == 'UU':
        return c
    caps = prepare_inlet_mass_capacities(c)
    return replace(c, **{
        'fluid_' + label: replace(side, mass_flow_kg_s=side.u_mps * caps[label])
        for label, side, kind in zip('AB', (c.fluid_A, c.fluid_B), mass, strict=True) if kind == 'm'
    })


def check_real_solution(r):
    assert r['abi'] == 2 and r['status'] == 'ok', (r['status'], r['reason'], r['diagnostics'])
    d = r['diagnostics']
    assert d['replay_defect'] <= 1e-10 and d['linear_residual'] <= 1e-10
    assert d['energy_balance'] <= 1e-8 and d['energy_exchange_balance_A'] <= 1e-8
    values = r['values']
    qa = values['Q_adv_A']
    assert qa > 0 and abs(qa + values['Q_adv_B']) <= 1e-8 * max(1., qa)
    assert abs(qa - values['exchange_A_to_solid']) <= 1e-8 * max(1., qa)
    assert not r['has_partial_gradient']
    for name in METRICS:
        assert d['linear_' + name] <= 1e-10 and d['iterations_' + name] <= 80
        assert set(r['gradients'][name]) == {*FIELDS, 'd_scale_F_A', 'd_scale_F_B', 'd_scale_K_A', 'd_scale_K_B'}


def gradient_difference(r, reference):
    def difference(x, y):
        norm = np.linalg.norm(y)
        return np.linalg.norm(np.subtract(x, y)) / norm if norm else np.linalg.norm(x)

    errors = []
    for name in METRICS:
        for field, expected in reference['gradients'][name].items():
            errors.append(difference(r['gradients'][name][field], expected))
        errors.append(difference(r['partial_u_in'][name], reference['partial_u_in'][name]))
        actual = r['partial_reference'][name]
        expected = reference['partial_reference'][name]
        assert actual.keys() == expected.keys()
        errors.append(difference([actual[k] for k in expected], list(expected.values())))
    assert np.max(errors) <= 1e-6
    return max(errors)


@pytest.mark.parametrize('dim', [2, 3])
@pytest.mark.parametrize('a,b,pressure,mass,temperatures', [
    ('sco2', 'water', 8e6, 'mm', (328., 314.)),
    ('water', 'sco2', 8e6, 'Um', (328., 314.)),
    ('sco2', 'sco2', 8e6, 'UU', (310., 305.)),
    ('sco2', 'air', 8e6, 'Um', (328., 314.)),
    ('air', 'sco2', 8e6, 'mU', (328., 314.)),
    ('co2', 'water', 8e6, 'mU', (328., 314.)),
    ('water', 'co2', 8e6, 'Um', (328., 314.)),
    ('co2', 'water', 5e6, 'UU', (300., 295.)),
    ('water', 'co2', 5e6, 'mm', (300., 295.)),
])
def test_true_h_coupled_directions(dim, a, b, pressure, mass, temperatures, evidence):
    c = real_config(dim, a, b, pressure, mass, temperatures)
    case = prepare_adjoint(c, primal_tol=None, second_order_upwind=dim == 2 or a == b)
    assert case.controls['fixed_mass'] == tuple(mode == 'm' for mode in mass)
    r = case.solve(OBJECTIVES, options={'backend': 'schur', 'return_fields': True})
    lu = case.solve(options={'backend': 'lu'})
    for result in (r, lu):
        check_real_solution(result)
    d = r['diagnostics']
    assert d['fill_thermal'] > 0 and lu['diagnostics']['fill_full'] > 0
    assert all(r['values'][name] == lu['values'][name] for name in METRICS)
    error = gradient_difference(r, lu)
    assert r['shape'] == ((8, 6) if dim == 2 else (6, 4, 3))
    cells = np.prod(r['shape'])
    internal = sum(cells - cells // width for width in r['shape'])
    for axis, (label, fluid) in enumerate(zip('AB', (a, b), strict=True)):
        assert d['dof_' + label] == cells + internal + cells // r['shape'][axis] + (fluid != 'water')
        relation = 'eos_h_TP' if fluid in ('sco2', 'co2') else 'integral_cp_T'
        assert r['meta']['energy_relation_' + label] == relation and d['exact_final_' + label]
        assert 0 < d['temperature_min_K_' + label] <= d['temperature_max_K_' + label]
        assert 0 < d['pressure_min_Pa_' + label] <= d['pressure_max_Pa_' + label]
        assert d['replay_metric_' + label] <= 1e-10
    assert d['variables'] == d['dof_A'] + d['dof_B'] + 3 * cells + (2 if dim == 2 else 0)
    assert d['max_flow_dof_per_side'] == max(d['dof_A'], d['dof_B'])
    # The official volume uses first-order momentum. The adjoint also tests second-order momentum.
    if dim == 2 or not d['sou']:
        _, _, report = compute(c, control=control())
        for name in METRICS[:6]:
            assert r['values'][name] == pytest.approx(report.metrics[name.replace('_adv', '')].value, rel=1e-6)

    rng = np.random.default_rng(989)
    fields = ('K', 'A0_A', 'eps_A', 'eps_B', 'Dh_A', 'k_ss', 'L', 'cF', 'A0_B', 'Dh_B')
    # Resolve small changes in the plane outlet temperature. Volume faces need smaller steps.
    steps = (2e-5, 1e-5) if dim == 2 else (3e-6, 1.5e-6)
    sweeps = []
    for _ in range(3):
        direction = {k: r['fields'][k] * rng.uniform(.1, .4, r['shape']) for k in fields}
        ad, fd, same, raw, replay = scan(case, r, direction, (0., 0.), steps)
        assert all(same), (d['active_fingerprint'], same)
        errors = np.abs(fd[:, :len(METRICS)] / ad[:len(METRICS)] - 1)
        assert np.max(errors) <= 1e-4, (ad, fd, errors)
        sweeps.append(dict(steps=steps, active=same, raw=raw, replay=replay, errors=errors.tolist()))
    evidence.append(dict(index='G4', args=(dim, a, b, pressure, mass), primal_id=r['primal_id'],
                         meta=r['meta'], diagnostics=d, lu_error=error, sweeps=sweeps))


@pytest.mark.parametrize('hot,cold,speed', [(315., 300., .15), (308., 295., .10), (330., 305., .05)])
def test_sco2_near_critical_preconditioners(hot, cold, speed, evidence):
    c = real_config(3, 'sco2', 'sco2', 8e6, 'UU', (hot, cold), speed=speed, grid=(12, 8, 8))
    case = prepare_adjoint(c, primal_tol=None)
    results = []
    for pc in ('frozen', 'continuity_shift'):
        r = case.solve(options={'backend': 'schur', 'preconditioner': pc})
        check_real_solution(r)
        d = r['diagnostics']
        assert r['meta']['preconditioner_used'] == pc and d['preconditioner_switches'] == 0
        assert d['variables'] == 8098 and d['linear_residual'] <= 1e-11
        assert all(d['linear_' + name] <= 1e-11 for name in METRICS)
        assert all(0 < d['fill_' + block] <= 16_000_000 for block in ('A', 'B', 'thermal'))
        assert 0 < d['lu_peak_bytes'] <= d['peak_bytes_bound'] <= 2 << 30
        results.append(r)
        evidence.append(dict(index='G5', args=(hot, cold, speed, pc), primal_id=r['primal_id'],
                             meta=r['meta'], diagnostics=d))
    frozen, shifted = results
    assert frozen['values'] == shifted['values']
    gradient_difference(shifted, frozen)
    for name in METRICS:
        assert shifted['diagnostics']['iterations_' + name] < frozen['diagnostics']['iterations_' + name]


@pytest.mark.parametrize('b,borders', [('water', 1), ('sco2', 2)])
def test_real_pressure_borders_before_assembly(b, borders):
    c = real_config(3, 'sco2', b, 8e6, 'mm', (310., 305.), grid=(24, 12, 12))
    case = prepare_adjoint(c, primal_tol=None)
    limited = case.solve(options={'memory_bytes': 1024})
    assert limited['status'] == 'resource_limit' and limited['reason'] == 'assembly and Krylov workspace'
    assert limited['diagnostics']['variables'] == 37008 + borders
    local = replace(case, controls=dict(case.controls, sco2_local_pressure_a=True)).solve()
    assert local['status'] == 'unsupported_mode' and local['reason'] == '3D local pressure transport'
    for result in (limited, local):
        assert not result['values'] and not result['gradients'] and not result['has_partial_gradient']
        assert not result['partial_u_in'] and not result['partial_reference']


def test_true_h_rejects_incomplete_solves():
    c = real_config(3, 'sco2', 'sco2', 8e6, 'mm', (310., 305.))
    case = prepare_adjoint(c, primal_tol=None, preconditioner='continuity_shift')
    for option, status in (({'max_steps': 1}, 'linear_failed'), ({'replay_tol': 1e-16}, 'primal_not_stationary')):
        result = case.solve(options=option)
        assert result['status'] == status and result['meta']['preconditioner'] == 'continuity_shift'
        assert not result['gradients'] and not result['partial_u_in'] and not result['partial_reference']
        assert not result['has_partial_gradient']


def test_native_adjoint_cell_limit():
    c = cfg(3)
    boundary = replace(c, solver=replace(c.solver, Nx=24, Ny=12, Nz=12))
    limited = prepare_adjoint(boundary).solve(options={'memory_bytes': 1024})
    assert limited['status'] == 'resource_limit' and limited['reason'] == 'assembly and Krylov workspace'
    c = replace(c, solver=replace(c.solver, Nx=24, Ny=12, Nz=13))
    result = prepare_adjoint(c).solve()
    assert result['status'] == 'resource_limit' and result['reason'] == 'cell limit'
    assert not result['gradients'] and not result['has_partial_gradient']
    benchmark = prepare_adjoint(c, controlled_benchmark=True).solve(options={'memory_bytes': 1024})
    assert benchmark['status'] == 'resource_limit' and benchmark['reason'] == 'assembly and Krylov workspace'


@pytest.mark.parametrize('dim', (2, 3))
def test_exact_report_metrics_and_abi(dim):
    assert extensions.require_adjoint_capability() == 2
    module = solver_module()
    assert (module.INTERFACE_VERSION, module.A1_INTERFACE_VERSION) == (3, 1)
    c = cfg(dim)
    solver = replace(c.solver, Nx=4, Ny=3, Nz=2 if dim == 3 else 1, mom_tol=1e-12, mass_local_tol=1e-12,
                     mass_global_tol=1e-12, outer_tol_K=1e-12, model_h_temperature_tol_K=1e-12,
                     model_h_q_relative_tol=1e-12, max_outer_ltne=100)
    c = replace(c, solver=solver)
    _, _, report = compute(c, control=control())
    case = prepare_adjoint(c)
    r = solve_checked(case)
    for name in METRICS[:6]:
        assert r['values'][name] == report.metrics[name.replace('_adv', '')].value
    surrogate = case.solve(['Q_adv_A'], surrogate_fields=r['fields'], values_only=True)
    assert surrogate['status'] == 'ok' and surrogate['source'] == 'geometry_surrogate_v1'
    assert surrogate['primal_id'] != r['primal_id'] and not surrogate['gradients']
    assert not surrogate['partial_u_in'] and not surrogate['partial_reference'] and not surrogate['has_partial_gradient']
    assert surrogate['values']['Q_adv_A'] == pytest.approx(r['values']['Q_adv_A'], rel=1e-11)
    assert c.solver == solver


@pytest.mark.parametrize('dim,delta', list(product((2, 3), (0.0, 0.12))))
def test_legacy_shared_fields(dim, delta, evidence):
    c = cfg(dim, layout='', delta=delta)
    c = replace(c, df_mode='cfd_smooth', flags=replace(c.flags, desktop_hx_v1=False),
                fluid_B=replace(c.fluid_B, P_in_Pa=2e5),
                solver=replace(c.solver, Nx=4, Ny=3, Nz=2 if dim == 3 else 1))
    case = prepare_adjoint(c)
    r = solve_checked(case)
    assert r['diagnostics']['legacy']
    pattern = np.linspace(0.1, 0.9, r['fields']['K'].size).reshape(r['shape'])
    if dim == 3:
        pattern[:, :, 1] = pattern[:, :, 0]
    fields = {key: arr * pattern for key, arr in r['fields'].items()
              if key in ('eps_A', 'eps_B', 'A0_A', 'A0_B', 'Dh_A', 'Dh_B')}
    row = verify(case, r, 'shared', 'graded', fields, (0., 0.), ['Q_adv_A', 'dP_A', 'dP_B'])
    evidence.append(dict(index='legacy', args=(dim, delta), diagnostics=r['diagnostics'], sweeps=[row]))


@pytest.mark.parametrize('delta', [0., 0.12])
def test_legacy_weak_absolute_pressure(delta, evidence):
    # The 2 MPa offset removes significant digits from a 0.01 Pa derivative.
    # Fit the even truncation terms of central FD on two disjoint sets of wider steps.
    c = cfg(2, layout='', delta=delta)
    c = replace(c, df_mode='cfd_smooth', flags=replace(c.flags, desktop_hx_v1=False),
                solver=replace(c.solver, Nx=4, Ny=3))
    case = prepare_adjoint(c)
    base = solve_checked(case)
    fields = {k: base['fields'][k] for k in ('eps_A', 'eps_B', 'A0_A', 'A0_B')}
    steps = np.linspace(0.14, 0.03, 45)
    ad, fd, same, raw, replay = scan(case, base, fields, (0., 0.), (*steps.tolist(), *STEPS))
    assert all(same)
    rows = []
    for j in (2, 3):
        wide = fd[:len(steps), j]
        estimates = [np.polynomial.polynomial.polyfit(steps[i::2] ** 2, wide[i::2], 3)[0] for i in (0, 1)]
        gap = abs(estimates[0] - estimates[1]) / max(map(abs, estimates))
        assert gap < 5e-7
        estimate = np.polynomial.polynomial.polyfit(steps ** 2, wide, 3)[0]
        error = abs(ad[j] - estimate) / max(abs(ad[j]), abs(estimate))
        assert error < 1e-6
        rows.append(dict(name=NAMES[j], ad=ad[j], fd=fd[:, j].tolist(), gap=gap, estimate=estimate, error=error))
    evidence.append(dict(index='weak', args=(2, delta), diagnostics=base['diagnostics'], sweeps=[
        dict(field='shared', where='uniform', steps=[*steps.tolist(), *STEPS], active=same, raw=raw,
             replay=replay, results=rows)]))


def test_strict_minmod_ignores_roundoff_and_rejects_an_active_face():
    from tests.python.optimization.test_adjoint_layer_b import mass_case
    from tm1.applications.optimization.adjoint_design import DesignProblem

    settings, base = mass_case()
    for grid in ((4, 3, 2), (8, 6, 4)):
        cfg = replace(base, solver=replace(base.solver, Nx=grid[0], Ny=grid[1], Nz=grid[2]))
        problem = DesignProblem(replace(settings, grid=grid), base_config=cfg, branch_policy='reject')
        geometry = problem._geometry(problem.x0)[-1]
        result = problem.case.solve(surrogate_fields=geometry.fields, options={'branch_policy': 'reject'})
        d = result['diagnostics']
        if grid[0] == 4:
            assert result['status'] == 'ok' and result['gradients']
            assert d['thermal_upwind_roundoff'] > 0
            assert d['thermal_upwind_active_margin'] > d['thermal_upwind_margin']
            assert d['thermal_minmod_active_margin'] > 0
        else:
            assert result['status'] == 'nonsmooth' and 'thermal_minmod side=A active_margin=0' in result['reason']
            assert d['thermal_minmod_active_margin'] == 0 and d['thermal_minmod_roundoff'] > 0
            assert abs(d['branch_flux_kg_s']) > d['branch_roundoff_kg_s'] > 0
            assert not result['gradients'] and not result['partial_u_in'] and not result['partial_reference']
            assert result['has_partial_gradient'] is False


@pytest.mark.parametrize('dim', (2, 3))
def test_fail_closed(dim):
    c = config_for((dim, True), 'air', 'water', False, 'UU', True)
    case = prepare_adjoint(c)
    token = cancel_token()
    token.cancel()
    single = (replace(case, prepared=dict(case.prepared, solve_b=False)) if dim == 3
              else replace(case, controls=dict(case.controls, second_order_upwind=False)))
    tied = replace(c, fluid_B=replace(c.fluid_B, T_in_K=c.fluid_A.T_in_K))
    bad = np.zeros(tuple(len(w) for w in case.prepared['widths']))
    for result, status in (
        (single.solve(), 'unsupported_mode'),
        (case.solve(cancel=token), 'cancelled'),
        (case.solve(options={'memory_bytes': 1024}), 'resource_limit'),
        (case.solve(options={'max_steps': 1}), 'linear_failed'),
        (case.solve(options={'replay_tol': 1e-16}), 'primal_not_stationary'),
        (adjoint(c, primal_tol=None), 'primal_not_stationary'),
        (adjoint(tied, options={'branch_policy': 'reject'}), 'nonsmooth'),
        (case._test_perturb({'K': bad}), 'unsupported_mode'),
    ):
        assert result['status'] == status, (status, result['status'], result['reason'])
        assert not result['gradients'] and not result['partial_u_in'] and not result['partial_reference']
        assert result['has_partial_gradient'] is False
    with pytest.raises(ValueError):
        case.solve(options={'rtol': 1e-5})
    with pytest.raises(ValueError):
        case.solve([dict(id='fake', weights={'Q_adv_A': 1.})])
    with pytest.raises(ValueError):
        case.solve(['Q_richardson_A'])
    with pytest.raises(ValueError):
        case.solve(surrogate_fields={'K': bad})
    with pytest.raises(ValueError):
        replace(case, prepared=dict(case.prepared, adjoint_fields={})).solve()


@pytest.mark.parametrize('dim', (2, 3))
def test_mismatched_port_evidence(dim):
    case = prepare_adjoint(cfg(dim))
    side, other = case.prepared['sides']
    if dim == 2:
        opening, *rest = side['openings']
        side = dict(side, openings=(np.zeros_like(opening), *rest))
    else:
        side = dict(side, inlet_opening=np.zeros_like(side['inlet_opening']))
    bad = replace(case, prepared=dict(case.prepared, sides=(side, other)))
    if dim == 2:
        with pytest.raises(ValueError, match='port geometry'):
            bad.solve()
    else:
        result = bad.solve()
        assert result['status'] == 'unsupported_mode' and not result['gradients']
