from __future__ import annotations

from dataclasses import asdict
import json

import pytest

from tm1.api import design_multi_fidelity
from tm1.applications.design import record
from tm1.applications.design.cases import DesignCase
from tm1.applications.design.forward import forward
from tm1.applications.design.multi_fidelity import (
    MULTI_FIDELITY_FORMAT,
    multi_fidelity_design,
    resize_candidate_coarse_3d,
)
from tm1.applications.design.sizing import Design
from tm1.applications.design.verify_3d import check_screening_basis
from tm1.applications.design.workflow import full_3d_candidates
from tm1.run_control.module_ports import RunControl


def _air_water_case() -> DesignCase:
    return DesignCase(
        case=1,
        hot_fluid='air',
        cold_fluid='water',
        mdot_h=0.015,
        mdot_c=0.15,
        T_in_h=380.0,
        T_in_c=300.0,
        P_in_h=101325.0,
        P_in_c=200000.0,
        Q=450.0,
        dT=None,
        dPlim_h=0.08,
        dPlim_c=0.05,
    )


def test_shanghai_grid_plan_keeps_counts_and_uniform_spacing():
    import numpy as np
    from tm1.applications.design.verify_3d import select_verification_grids
    from tm1.preprocess.api import prepare_case
    from tests.python.support.cases_3d import air_air_config

    config = air_air_config()
    lengths = (config.geometry.L_dom_m, config.geometry.H_dom_m, config.geometry.Lz_m)
    plan = select_verification_grids(*lengths, .0034, port_template_kind='shanghai_staggered')
    assert plan['coarse_grid'] == (92, 14, 10)
    assert plan['fine_grid'] == (156, 26, 18)
    for level in ('coarse_grid', 'fine_grid'):
        counts = plan[level]
        config.solver.Nx, config.solver.Ny, config.solver.Nz = counts
        case = prepare_case(config, case_id=level)
        for axis, n, length in zip('xyz', counts, lengths):
            np.testing.assert_array_equal(case.grid['d' + axis], np.full(n, length / n))


def test_multi_fidelity_custom_partial_port_l0_l1():
    case = _air_water_case()
    custom_ports = {
        'kind': 'partial_template',
        'side_A': {'dir': 0, 'in_ctr_frac': 0.5, 'in_w_frac': 1.0, 'out_ctr_frac': 0.5, 'out_w_frac': 1.0},
        'side_B': {'dir': 2, 'in_ctr_frac': 0.25, 'in_w_frac': 0.30, 'out_ctr_frac': 0.75, 'out_w_frac': 0.30},
    }
    report = multi_fidelity_design(
        [case],
        port_template=custom_ports,
        mode='fixed',
        arrangement='cross',
        cell=('Gyroid', 7.0, 0.6),
        coarse_grid=(12, 12, 8),
        resize_iterations=2,
        fine_check=False,
    )
    assert report['format'] == MULTI_FIDELITY_FORMAT
    assert report['port_template']['kind'] == 'partial_template'
    assert report['l0_feasible_shortlist'] == 1
    assert len(report['l1_candidates']) == 1
    cand = report['l1_candidates'][0]
    assert cand['coarse_conditions'][0]['status'] == 'completed'
    assert cand['coarse_conditions'][0]['metrics']['Q_hot_W'] > 0.0
    assert cand['trace']
    assert report['timings_s']['l1_coarse_3d_s'] < 30.0


def test_resize_candidate_coarse_3d_expands_undersized_design():
    base = _air_water_case()
    tight_case = DesignCase(
        case=base.case,
        hot_fluid=base.hot_fluid,
        cold_fluid=base.cold_fluid,
        mdot_h=base.mdot_h,
        mdot_c=base.mdot_c,
        T_in_h=base.T_in_h,
        T_in_c=base.T_in_c,
        P_in_h=base.P_in_h,
        P_in_c=base.P_in_c,
        Q=1050.0,
        dT=None,
        dPlim_h=0.015,
        dPlim_c=0.05,
    )
    undersized = Design(
        feasible=True,
        topo='Gyroid',
        l=7.0,
        t=0.6,
        s=0.05,
        Lx=0.04,
        height=0.05,
        arrangement='cross',
        V=0.05 * 0.05 * 0.04,
        weight=0.1,
    )
    custom_ports = {
        'kind': 'partial_template',
        'side_B': {'dir': 2, 'in_ctr_frac': 0.25, 'in_w_frac': 0.25, 'out_ctr_frac': 0.75, 'out_w_frac': 0.25},
    }
    res = resize_candidate_coarse_3d(
        undersized,
        [tight_case],
        port_template=custom_ports,
        coarse_grid=(10, 10, 8),
        resize_iterations=2,
        prop_model='const',
    )
    assert res['resized'] is True
    assert res['resize_steps'] >= 1
    assert res['design'].Lx > undersized.Lx
    assert res['design'].s > undersized.s
    assert len(res['trace']) >= 2
    assert res['trace'][-1]['worst_margin_norm'] > res['trace'][0]['worst_margin_norm']
    scaled = res['design']
    expected = forward(tight_case, scaled.topo, scaled.l, scaled.t, scaled.s, scaled.Lx,
                       scaled.arrangement, height=scaled.height, prop_model='const')
    assert scaled.percase[0]['Q_W'] == pytest.approx(expected.Q_hot, rel=1e-12)
    assert scaled.dP_hot_max == pytest.approx(expected.dP_hot_frac, rel=1e-12)
    assert not undersized.percase


def _field_candidate():
    from tests.python.worker.test_desktop_hx_matrix import cfg
    from tm1.preprocess.api import prepare_inlet_mass_capacities

    config = cfg(layout='XY')
    caps = prepare_inlet_mass_capacities(config)
    case = DesignCase(
        1, 'air', 350., 2e5, caps['A'] * config.fluid_A.u_mps,
        'water', 320., 2e6, caps['B'] * config.fluid_B.u_mps, 164.1, .5, .5, desktop_hx_v1=True,
    )
    candidates = full_3d_candidates(
        [case], config.to_dict(), [(.06, .03, .03)], arrangement='cross', control=RunControl(cpu_threads=1),
    )
    return case, candidates[0]


def test_resize_full_3d_matches_independent_same_size_candidate():
    case, original = _field_candidate()
    ctrl = RunControl(cpu_threads=1)
    options = dict(coarse_grid=(8, 6, 4), df_mode='experimental', k_s=16., rho_s=7900., control=ctrl)
    result = resize_candidate_coarse_3d(original, [case], resize_iterations=1, **options)
    scaled = result['design']
    assert result['resized'] and scaled.Lx > original.Lx
    rebuilt, = full_3d_candidates(
        [case], original.fixed_template, [(scaled.Lx, scaled.s, scaled.height)],
        arrangement=original.arrangement, control=ctrl,
    )
    reference = resize_candidate_coarse_3d(rebuilt, [case], resize_iterations=0, **options)
    row, expected = result['coarse_conditions'][0], reference['coarse_conditions'][0]
    assert row['status'] == expected['status'] == 'completed'
    assert row['zones']['enabled'] is True and row['zones'] == expected['zones']
    assert row['delta_levelset'] == expected['delta_levelset'] == .12
    assert row['metrics']['Q_hot_W'] == expected['metrics']['Q_hot_W']
    assert row['constraints'] == expected['constraints']
    assert not result['trace'][0]['all_constraints_passed'] and row['constraints']['passed']
    assert scaled.weight == pytest.approx(scaled.V * 7900 * (1 - expected['mean_porosity']), rel=1e-12)
    assert result['trace'][0]['weight_kg'] > 0
    assert scaled.weight == result['trace'][-1]['weight_kg'] == reference['design'].weight
    check_screening_basis(scaled, [case])
    restored = record.design(json.loads(json.dumps(record.candidate_row(scaled))))
    check_screening_basis(restored, [case])
    assert restored.fixed_template == original.fixed_template
    assert restored.drag_basis == original.drag_basis
    assert {'fixed_template', 'drag_basis'}.isdisjoint(asdict(scaled))
    assert 'evaluation' not in record.candidate_row(Design(True))


@pytest.mark.parametrize('before_first_solve', [True, False])
def test_resize_rejects_changed_template_before_solve_or_resize(monkeypatch, before_first_solve):
    from tm1.applications.design import multi_fidelity

    case, design = _field_candidate()
    evaluate = multi_fidelity.evaluate_3d_condition
    calls = []

    def change_template(current, *args, **kwargs):
        calls.append(current.Lx)
        row = evaluate(current, *args, **kwargs)
        current.fixed_template['geometry']['delta_levelset'] = 0.
        return row

    if before_first_solve:
        design.fixed_template['geometry']['delta_levelset'] = 0.
    monkeypatch.setattr(multi_fidelity, 'evaluate_3d_condition', change_template)
    with pytest.raises(ValueError, match='invalid full_3d template'):
        resize_candidate_coarse_3d(design, [case], coarse_grid=(8, 6, 4), resize_iterations=1,
                                   df_mode='experimental', control=RunControl(cpu_threads=1))
    assert calls == ([] if before_first_solve else [design.Lx])


def test_resized_co2_mass_matches_prepared_geometry_through_recommendation():
    case = DesignCase(1, 'co2', 350., 8e6, .019, 'water', 320., 2e6, .065,
                      810., .1, .1, desktop_hx_v1=True)
    report = design_multi_fidelity(dict(
        cases=[case], mode='fixed', arrangement='cross', cell=['Gyroid', 4.5, .6], df_mode='experimental',
        coarse_grid=[8, 6, 4], fine_grid=[12, 9, 6], resize_iterations=2, fine_check=True,
    ), control=RunControl(cpu_threads=1))
    coarse = report['l1_candidates'][0]
    assert coarse['resized']
    verification = report['verification_3d']
    candidate = verification['candidates'][0]
    assert verification['recommendation_track'] == 'exploration'
    assert candidate['fine_check_status'] == 'passed_exploration'
    porosity = coarse['coarse_conditions'][0]['mean_porosity']
    assert porosity == pytest.approx(.591, abs=1e-12)
    for stage in ('coarse_conditions', 'fine_conditions'):
        assert candidate[stage][0]['mean_porosity'] == pytest.approx(porosity, abs=1e-12)
    for step in coarse['trace']:
        volume = step['Lx_m'] * step['s_m'] * step['height_m']
        assert step['V_m3'] == pytest.approx(volume, rel=1e-12)
        assert step['weight_kg'] == pytest.approx(7900. * volume * (1. - porosity), rel=1e-12)
    for row in (candidate, candidate['approx'], verification['recommended']):
        assert row['V_m3'] == coarse['trace'][-1]['V_m3']
        assert row['weight_kg'] == coarse['trace'][-1]['weight_kg']


def test_json_resized_approximation_matches_forward_at_final_size():
    case = _air_water_case()
    data = asdict(case)
    del data['desktop_hx_v1']
    request = dict(
        cases=[data], mode='fixed', arrangement='cross', cell=['Gyroid', 7., .6],
        coarse_grid=[12, 12, 8], fine_grid=[16, 16, 12], resize_iterations=2, fine_check=True,
        port_template=dict(
            kind='partial_template',
            side_A=dict(dir=0, in_ctr_frac=.5, in_w_frac=1., out_ctr_frac=.5, out_w_frac=1.),
            side_B=dict(dir=2, in_ctr_frac=.25, in_w_frac=.2, out_ctr_frac=.75, out_w_frac=.2),
        ),
    )
    ctrl = RunControl(cpu_threads=1)
    report = design_multi_fidelity(json.loads(json.dumps(request)), control=ctrl)
    trace = report['l1_candidates'][0]['trace']
    approx = report['verification_3d']['candidates'][0]['approx']
    assert approx['Lx_m'] == trace[-1]['Lx_m'] > trace[0]['Lx_m']
    ref = forward(case, *request['cell'], approx['s_m'], approx['Lx_m'], 'cross', height=approx['height_m'],
                  k_s=16., prop_model='mean', df_mode='cfd_smooth', control=ctrl)
    actual, = approx['percase']
    assert actual['Q_W'] == pytest.approx(ref.Q_hot, rel=1e-12)
    assert actual['Q_cold_W'] == pytest.approx(ref.Q_cold, rel=1e-12)
    assert actual['dP_hot_frac'] == approx['dP_hot_max_frac'] == ref.dP_hot_frac > case.dPlim_h
    assert actual['dP_cold_frac'] == approx['dP_cold_max_frac'] == ref.dP_cold_frac
    assert actual['dP_hot_Pa'] == ref.dP_hot_frac * case.P_in_h
    assert actual['dP_cold_Pa'] == ref.dP_cold_frac * case.P_in_c
    assert actual['T_out_hot_K'] == approx['T_out_hot_max_K'] == ref.T_out_hot
    assert actual['T_out_cold_K'] == ref.T_out_cold


def test_multi_fidelity_rejects_invalid_port_template():
    case = _air_water_case()
    with pytest.raises(ValueError, match='unsupported port_template'):
        multi_fidelity_design([case], port_template='nonexistent_ports', mode='fixed', cell=('Gyroid', 7.0, 0.6))
