"""Check thermal passes, screening records and full-grid verification."""

from dataclasses import replace
from itertools import product
from types import SimpleNamespace

import pytest
from tests.python.worker.test_desktop_hx_matrix import cfg, control, FLUIDS
from tm1.applications.design import workflow
from tm1.applications.design.sizing import size_fixed_cell
from tm1.data_types.portable_data import mutable_data
from tm1.physical_models.nu_correlations import NU_LAM_FLOOR, nu_sco2_selected, sco2_effective_nu_config
from tm1.preprocess.api import prepare_quick_design
from tm1.preprocess.quick_design import resolve_study_drag_basis
from tm1.solvers.api import run_case
from tm1.applications.design.cases import DesignCase
from tm1.applications.design.forward import forward
from tm1.applications.design import record, verify_3d


def quick_case(a='co2', f='sco2'):
    c = cfg(a=a, f=f)
    return DesignCase(
        1,
        a,
        350.0,
        c.fluid_A.P_in_Pa,
        0.006,
        f,
        320.0,
        c.fluid_B.P_in_Pa,
        0.007,
        30.0,
        0.5,
        0.5,
        desktop_hx_v1=True,
    )


@pytest.mark.parametrize('a,f', list(product(FLUIDS, repeat=2)))
@pytest.mark.parametrize('model', ['const', 'mean'])
def test_four_fluid_screening(a, f, model):
    case = quick_case(a, f)
    basis = resolve_study_drag_basis(
        [case], [('Diamond', 4.0, 0.3), ('Gyroid', 8.0, 0.6)], df_mode='experimental'
    )
    assert (
        not basis['stayed_smooth']
        and basis['requested_df_mode'] == basis['effective_df_mode'] == 'experimental'
    )
    assert set(basis['groups']) == {'Diamond', 'Gyroid'}
    r = forward(
        case, 'Gyroid', 6.4, 0.46, 0.03, 0.06, prop_model=model, df_mode='experimental', control=control()
    )
    assert r.run_status['converged'] and r.run_status['physical_validation'] == 'not_established'
    assert len(r.run_status['passes']) == (2 if model == 'mean' else 1)
    assert r.Q_hot > 0 and 0 < r.dP_hot_frac < 1 and 0 < r.dP_cold_frac < 1
    evidence = r.run_status['calibration_evidence']
    assert evidence['overall']['status'] == 'extrapolated'
    for label, fluid in zip('AB', (a, f)):
        row = evidence['sides'][label]
        assert row['drag_basis'] == basis['groups']['Gyroid']['1'][label]
        assert row['thermal']['alpha_applied'] == (fluid == 'sco2')
        assert row['drag']['sF_or_range'] == r.drag_basis['sides'][label]['scale_F']
        assert not row['drag']['pressure_multiplier_applied']
        assert not row['measured_match']


@pytest.mark.parametrize('top', ['Diamond', 'Gyroid'])
def test_actual_sco2_pr_alpha_and_floor(top):
    def evaluate(mdot):
        op = replace(quick_case('sco2', 'air'), mdot_h=mdot)
        c = prepare_quick_design(op, top, 7.0, 0.6, 0.03, 0.06, case_id='alpha', df_mode='experimental')
        r = run_case(c, control())
        side = r.run_status['passes'][0]['sides']['A']
        p = c.parameters
        expected = float(
            nu_sco2_selected(
                top, side['Re'], side['Pr'], 7.0, p['D_h'] * 1000, settings=sco2_effective_nu_config()
            )
        )
        actual = side['h_v'] * p['D_h'] / p['A_0'] / r.metadata['properties']['A']['k']
        assert actual == pytest.approx(max(expected, NU_LAM_FLOOR), rel=1e-12)
        return expected

    lo, hi = 1e-8, 0.006
    assert evaluate(lo) < NU_LAM_FLOOR < evaluate(hi)
    for _ in range(10):
        crossing = (lo * hi) ** 0.5
        if evaluate(crossing) > NU_LAM_FLOOR:
            hi = crossing
        else:
            lo = crossing
    assert hi / lo < 1.02


def test_size_readback_and_tamper(tmp_path):
    op = quick_case()
    d = size_fixed_cell(
        [op], 'Gyroid', 6.4, 0.46, df_mode='experimental', prop_model='mean', control=control()
    )
    assert d.feasible and not d.drag_basis['stayed_smooth']
    path = tmp_path / record.FILE_NAME
    record.write(
        path,
        cases_file='inline',
        cases=[op],
        options={'df_mode': 'experimental'},
        designs=[d],
        termination_reason='completed',
        elapsed_s=1.0,
        provenance={},
    )
    saved = record.read(path)
    restored = record.design(saved['rows'][0])
    assert record.design_case(saved['inputs']['cases'][0]) == op
    verify_3d.check_screening_basis(restored, [op])
    restored.drag_basis['conditions']['1']['B']['drag_basis']['Nu_version'] = 'stale'
    with pytest.raises(ValueError):
        verify_3d.check_screening_basis(restored, [op])
    with pytest.raises(ValueError):
        resolve_study_drag_basis(
            [op, replace(op, case=2, desktop_hx_v1=False)], [('Diamond', 4.0, 0.3)], df_mode='experimental'
        )


def test_full_route_preserves_offset_and_field(tmp_path):
    dc = quick_case()
    cf = cfg(3, 'co2', 'sco2', layout='XYZ')
    args = dict(
        cases_file='desktop-inline',
        output_dir=str(tmp_path / 'search'),
        inline_cases=[record.case_row(dc)],
        df_mode='experimental',
        arrangement='cross',
        evaluation='full_3d',
        template_config=cf.to_dict(),
        envelopes_m=[[0.06, 0.03, 0.03]],
        verify_3d=dict(coarse_grid=[8, 6, 4], fine_grid=[12, 9, 6]),
        k_s_W_mK=16.0,
        rho_s_kg_m3=7900.0,
    )
    ctx = SimpleNamespace(control=control(), cause=None)
    r = workflow.search(args, ctx)
    assert ctx.cause is None and r['state'] == 'completed'
    loaded = record.read(r['outputs']['record'])
    assert not loaded['screening']
    d = record.design(loaded['rows'][0])
    assert 'scale_F' not in d.drag_basis['sides']['A']
    assert d.dP_hot_max > 0
    vr = loaded['verification_3d']
    assert vr['recommendation_track'] == 'exploration'
    candidate = vr['candidates'][0]
    assert candidate['evaluation'] == 'full_3d'
    assert 'risk_change' in candidate
    for stage in ('coarse_conditions', 'fine_conditions'):
        row = candidate[stage][0]
        assert row['status'] == 'completed' and not row['eligibility']['formal_eligible']
        assert row['eligibility']['calibration_evidence']['layout'] == 'XYZ'
        assert row['delta_levelset'] == 0.12
        assert row['prescribed_mass_flow_kg_s'] == dict(A=dc.mdot_h, B=dc.mdot_c)
        assert row['zones']['config']['x_decision'] == cf.zones.config['x_decision']
    restored = verify_3d.build_3d_config(d, dc, grid=(12, 9, 6), df_mode='experimental')
    assert restored.flags.desktop_hx_v1 and restored.zones == cf.zones
    assert restored.geometry.delta_levelset == cf.geometry.delta_levelset
    amended = mutable_data(d.fixed_template)
    amended['geometry']['delta_levelset'] = 0.0
    d.fixed_template = amended
    with pytest.raises(ValueError):
        verify_3d.check_screening_basis(d, [dc])


def test_uncertified_mean_state_uses_a_real_volume(monkeypatch):
    from tm1.solvers import api

    solve = api.run_case

    def reject_mean(case, *args, **kwargs):
        if case.parameters.get('quick_desktop_hx_v1'):
            raise ValueError('requires full_3d for this mean state')
        return solve(case, *args, **kwargs)

    monkeypatch.setattr(api, 'run_case', reject_mean)
    monkeypatch.setattr(
        verify_3d, 'select_verification_grids', lambda *args, **kwargs: dict(coarse_grid=(8, 6, 4))
    )
    result = forward(
        quick_case(),
        'Gyroid',
        6.4,
        0.46,
        0.03,
        0.06,
        prop_model='mean',
        df_mode='experimental',
        control=control(),
    )
    assert result.run_status['evaluation'] == 'full_3d'
    assert result.run_status['calibration_evidence']['dimension'] == 3
    assert result.warnings


def test_desktop_seed_uses_local_capacity_and_exact_resources():
    from tm1.applications.design import desktop_design
    from tm1.preprocess.api import prepare_inlet_mass_capacities

    cf = cfg(3, 'co2', 'sco2', layout='XYZ')
    seed = desktop_design.seed(dict(config=cf.to_dict(), revision=1))
    caps = prepare_inlet_mass_capacities(cf)
    assert seed['mdot_hot_kg_s'] == pytest.approx(caps['A'] * cf.fluid_A.u_mps, rel=1e-12)
    assert seed['mdot_cold_kg_s'] == pytest.approx(caps['B'] * cf.fluid_B.u_mps, rel=1e-12)
    assert seed['warnings_zh'] and seed['desktop_hx_v1']
    assert seed['parameter_version'] == sco2_effective_nu_config().parameter_version
    seed['cases'] = [record.case_row(quick_case())]
    assert desktop_design._conditions(seed)[0]['resources_sha256'] == seed['resources_sha256']
