"""Verify screening, ranking and the saved model across BO stages."""

from copy import deepcopy
import numpy as np
import pytest

from tests.python.worker.test_desktop_hx_matrix import cfg, control
from tm1.applications.optimization.fine_check_recommendations import audit_fine_check_evidence
from tm1.cpp_interface import _native_df
from tm1.physical_models.design_fluids import fluid_props
from tm1.physical_models.envelope import R_AIR_DEFAULT
from tm1.postprocess.verification_policy import known_side_source_key, collect_per_side_drag_sources
from tm1.applications.optimization.parametric_space import build_parametric_space
from tm1.applications.optimization.parametric_optimizer import run_parametric_optimization as optimize
from tm1.preprocess.api import prepare_inlet_mass_capacities


def conditions(config=None):
    if config is None:
        config = cfg()
    caps = prepare_inlet_mass_capacities(config)
    return [('one', config, caps['A'] * config.fluid_A.u_mps, caps['B'] * config.fluid_B.u_mps)]


args = dict(variables=['L_dom_m', 'H_dom_m'], bounds=[(0.05, 0.08), (0.025, 0.05)], min_cells_per_axis=2)


@pytest.mark.parametrize('layout', ['', 'XY', 'XYZ'])
@pytest.mark.parametrize('a,f', [('air', 'water'), ('co2', 'sco2')])
def test_screen_and_round_grid(a, f, layout):
    cf = cfg(a=a, f=f, layout=layout)
    x = build_parametric_space(conditions(cf), **args)
    assert x._speed_window_used() is None and x.build_capacity_reference() is None
    assert x.to_dict()['evaluation_policy'] == 'desktop_hx_v1'
    assert x.to_dict()['delta_levelset'] == cf.geometry.delta_levelset
    v = [0.06, 0.03]
    candidate = x.build_condition_configs(v)[0][1]
    assert candidate.zones == cf.zones and candidate.geometry.delta_levelset == cf.geometry.delta_levelset
    r = x.check_analytic_feasibility(v)
    assert r['feasible'] and r['rounded_check']['ok']
    assert r['speed_window_used'] is None
    assert r['inlet_speeds_mps']['one'] == pytest.approx(
        dict(A=cf.fluid_A.u_mps, B=cf.fluid_B.u_mps), rel=1e-11
    )
    if a == 'air':
        assert r['speed_extrapolation_flags']
    if layout:
        assert not r['air_1d_df']
        with pytest.raises(ValueError, match='template'):
            build_parametric_space(
                conditions(cf), variables=['L_cell_mm', 't_wall_mm'], bounds=[(4.0, 8.0), (0.3, 0.6)]
            )
    proposals = [[0.06, 0.03], [0.02, 0.03], [0.06124, 0.03265]]
    mask, stats = x.screen_candidates_with_stats(proposals)
    np.testing.assert_array_equal(mask, [x.check_analytic_feasibility(v)['feasible'] for v in proposals])
    assert stats['scalar_fallback_count'] >= 2


@pytest.mark.parametrize('top', ['Gyroid', 'Diamond'])
def test_analytic_air_correction_only_multiplies_inertia(top):
    cf = cfg(layout='', top=top)
    kw = dict(variables=['L_cell_mm', 't_wall_mm'], bounds=[(4.0, 8.0), (0.3, 0.6)], min_cells_per_axis=2)
    space = build_parametric_space(conditions(cf), **kw)
    points = [[4.0, 0.3], [5.99999, 0.49999], [7.0, 0.6], [8.0, 0.6]]
    for length, wall in points:
        row = space.check_analytic_feasibility([length, wall])
        assert row['feasible']
        report = row['air_1d_df']['one.A']
        mass_flux, pressure, temp = report['G_kg_m2_s'], report['P_in_Pa'], report['T_min_K']
        K, cF = _native_df.fixed(top, length, wall)
        sf = _native_df.resolve_hx_v1(top, 'air', length, wall).item()
        assert report['scale_F'] == sf
        viscous = fluid_props('air', temp, pressure).mu * mass_flux / K
        inertia = cF * mass_flux**2 * sf
        ratio = 1 - 2 * R_AIR_DEFAULT * temp * report['L_flow_m'] * (viscous + inertia) / pressure**2
        assert report['outlet_squared_ratio'] == pytest.approx(ratio, rel=1e-12)
        assert row['rounded_check']['air_1d_df']['one.A']['scale_F'] > 0
    assert all(space.screen_candidates(points))
    bad = build_parametric_space([('one', cf, 20.0, 0.04)], **kw).check_analytic_feasibility(points[0])
    assert not bad['feasible'] and 'no_positive_outlet' in str(bad['reasons'])


def test_mixed_model_and_partial_port():
    base = cfg(a='co2', f='sco2', layout='')
    port = {
        'kind': 'partial_template',
        'side_B': dict(dir=3, in_w_frac=0.5, out_w_frac=0.5, in_ctr_frac=0.75, out_ctr_frac=0.25),
    }
    x = build_parametric_space(conditions(base), port_template=port, **args)
    assert x.check_analytic_feasibility([0.06, 0.03])['feasible']
    mismatch = conditions(base) + [('two', cfg(a='sco2', f='co2', layout=''), 0.003, 0.007)]
    with pytest.raises(ValueError, match='fluid'):
        build_parametric_space(mismatch, **args)


@pytest.mark.parametrize('layout,newline', [('XY', b'\r\n'), ('XY', b'\n'), ('XYZ', b'\n'), ('', b'\n')])
def test_real_coarse_rounded_and_fine(tmp_path, monkeypatch, layout, newline):
    import json

    from tests.python.solver.test_desktop_hx_replay import resource_copy
    from tm1.preprocess import desktop_hx

    req = {
        'objective_mode': 'pareto_q_dp',
        'conditions': {'one': {'Q_min_W': 20.0, 'dP_A_max_Pa': 1e5, 'dP_B_max_Pa': 1e5}},
    }
    path = tmp_path / 'study'
    base = cfg(layout=layout)
    stamp = resource_copy(tmp_path, monkeypatch, newline)
    with monkeypatch.context() as old:
        old.setattr(desktop_hx, 'resources_sha256', lambda: stamp)
        optimize(
            conditions(base),
            **args,
            control=control(),
            workers=1,
            method='sobol',
            n_init=1,
            n_iter=0,
            initial_candidates=[[0.06024, 0.03021]],
            parametric_requirements=req,
            output_dir=path,
            fine_check={'fine_grid': [12, 9, 6]},
        )
    resource_copy(tmp_path, monkeypatch, b'\r\n' if newline == b'\n' else b'\n')
    r = json.loads((path / 'optimization.json').read_bytes())
    assert r['history'][0]['condition_eligibility']['one']['calibration_evidence']['resources_sha256'] == stamp
    assert r['n_usable'] == r['n_coarse_exploration'] == 1 and r['n_coarse_formal'] == r['n_failed'] == 0
    assert r['history'][0]['point_verification_status'] == 'passed_exploration'
    assert r['recommendation_track'] == 'exploration'
    fine = json.loads(next(path.rglob('fine_check.json')).read_text(encoding='utf8'))
    assert set(fine['risk_change']) == {'rounding', 'refinement'}
    for change in fine['risk_change'].values():
        assert set(change) == {'added', 'removed'}
    assert audit_fine_check_evidence(path, r, strict=True)['valid']
    from tm1.applications.optimization.optimization_job import _load_parametric_design

    def load(grid, variant):
        return _load_parametric_design(path, r, 0, base.to_dict(), condition_id='one', grid=grid,
                                       requested_variant=variant)

    for grid, variant in (('coarse', 'raw'), ('coarse', 'rounded'), ('fine', 'rounded')):
        selected = load(grid, variant)
        assert selected['design_variant'] == variant
        assert selected['config']['zones'] == base.to_dict()['zones']
        assert selected['config']['solver']['Nx'] == (12 if grid == 'fine' else base.solver.Nx)
    row = r['history'][0]
    elig = row['condition_eligibility']['one']
    assert elig['calibration_evidence']['stage'] == 'solved'
    assert elig['extrapolation_flags'] and not elig['formal_eligible']
    sources = elig['drag_sources']
    assert all(known_side_source_key(sources[s]) for s in 'AB')
    for key in ('resources_sha256', 'formula_version', 'fluid', 'topology', 'Nu_version'):
        altered = deepcopy(sources)
        altered['B']['drag_basis'][key] = 'unknown'
        assert known_side_source_key(altered['B']) is None
        assert not collect_per_side_drag_sources([dict(drag_sources=sources), dict(drag_sources=altered)])[2]
    assert not collect_per_side_drag_sources([dict(drag_sources=sources), dict(drag_sources={})])[2]
    del row['drag_sources']['B']
    from tm1.applications.optimization.fine_check_policy import FineCheckEvidenceError

    with pytest.raises(FineCheckEvidenceError, match='invalid desktop HX evidence'):
        audit_fine_check_evidence(path, r, strict=True)
    row['drag_sources']['B'] = sources['B']
    from dataclasses import replace
    from tm1.file_io.case_io import load_case, save_case
    from tm1.data_types.compute_config import ComputeConfig
    from tm1.data_types.portable_data import mutable_data
    from tm1.preprocess.api import prepare_case

    directory = path / row['directory']
    batch = json.loads((directory / 'batch.json').read_bytes())
    case_file = directory / batch['conditions'][0]['case_file']
    saved = load_case(case_file)
    config = ComputeConfig.from_dict(mutable_data(saved.config_snapshot), prepared_grid=True)
    altered = replace(config, solver=replace(config.solver, max_iter_simple=config.solver.max_iter_simple + 1))
    save_case(prepare_case(altered, case_id=saved.case_id), case_file)
    with pytest.raises(ValueError, match='configuration differs'):
        load('coarse', 'raw')
