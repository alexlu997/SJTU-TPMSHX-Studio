"""Check the HX policy against independent interpolation and geometry identities."""

from dataclasses import replace

import numpy as np
import pytest

from tests.python.worker.test_desktop_hx_matrix import cfg
from tm1.cpp_interface import _native_df
from tm1.data_types.compute_config import ComputeConfig, FeatureFlags
from tm1.model_configs.model_parameters import load_preparation_df_parameters
from tm1.preprocess.api import prepare_case

DF = load_preparation_df_parameters()


def test_policy_is_explicit_and_versioned():
    assert 'desktop_hx_v1' not in ComputeConfig().to_dict()['flags']
    c = cfg()
    assert ComputeConfig.from_dict(c.to_dict()) == c
    assert c.sco2_nu.alpha_D == 4.1064 and c.sco2_nu.alpha_G == 2.4824
    assert c.sco2_nu.parameter_version == 'sco2-effective-nu-20260920-v1'
    for change in [
        dict(flags=FeatureFlags(desktop_hx_v1=1)),
        dict(df_mode='cfd_smooth'),
        dict(extrap=replace(c.extrap, allow=False)),
        dict(sco2_nu=replace(c.sco2_nu, alpha_D=1.0)),
        dict(sco2_nu=replace(c.sco2_nu, parameter_version='stale')),
    ]:
        with pytest.raises((TypeError, ValueError)):
            replace(c, **change).validate()


@pytest.mark.parametrize(
    'top,expected',
    [
        ('Diamond', [2.1045547501698243, 1.8024228153853061, 1.6217989251565954]),
        ('Gyroid', [3.6136249002148593, 2.849716742132993, 1.8803832730913033]),
    ],
)
def test_anchors_nodes_and_seams(top, expected):
    table = DF['air_specimen']

    def specimen(length, wall):
        return np.interp(
            length,
            table['L_nodes_mm'],
            [np.interp(wall, table['t_nodes_mm'], row) for row in table['sf'][top]],
        )

    def grid(nodes, extra):
        return np.unique(
            [
                np.clip(x + h * sign, nodes[0], nodes[-1])
                for x in nodes + extra
                for sign in (-1, 0, 1)
                for h in (1e-5, 1e-7, 1e-9)
            ]
        )

    lengths, walls = np.meshgrid(
        grid(DF['domain']['L_nodes_mm'], [4.3, 6.0, 6.38, 7.0, 8.0]),
        grid(DF['domain']['t_nodes_mm'], [0.33, 0.45, 0.5, 0.59]),
    )
    result = _native_df.resolve_hx_v1(top, 'air', lengths, walls)
    ref = DF['hx']['sf']['air'][top] * np.vectorize(specimen)(lengths, walls) / specimen(7.0, 0.5)
    np.testing.assert_allclose(result, ref, rtol=1e-12, atol=1e-13)
    got = _native_df.resolve_hx_v1(top, 'air', [4.0, 7.0, 8.0], [0.3, 0.6, 0.6])
    np.testing.assert_allclose(got, expected, rtol=1e-12, atol=1e-13)
    assert got[1] == expected[1]
    for fluid in ('water', 'co2', 'sco2'):
        got = _native_df.resolve_hx_v1(top, fluid, lengths, walls)
        assert np.all(got == DF['hx']['sf']['sco2' if fluid == 'co2' else fluid][top])


@pytest.mark.parametrize('top', ['Diamond', 'Gyroid'])
@pytest.mark.parametrize('fluid', ['co2', 'air'])
@pytest.mark.parametrize('dim', [2, 3])
def test_offset_swaps_both_pore_and_heat_fields(top, fluid, dim):
    def sample(d):
        return prepare_case(cfg(dim, fluid, top=top, delta=d), case_id='geom').design_fields

    zero = sample(0.0)
    np.testing.assert_array_equal(2 * zero['eps_A'], zero['eps_arr'])
    previous = zero['eps_A']
    for d in (1e-10, 0.02, 0.09, 0.2):
        pos, neg = sample(d), sample(-d)
        assert np.all(pos['eps_A'] >= previous)
        previous = pos['eps_A']
        for key in ('eps_arr', 'K_ss' if dim == 3 else 'K_ss_arr', 'K_m2', 'cF_per_m'):
            np.testing.assert_array_equal(pos[key], zero[key])
        for side, other in zip('AB', 'BA'):
            for k in ('eps_', 'A_0_', 'D_h_'):
                np.testing.assert_array_equal(pos[k + side], neg[k + other])
                if d < 1e-9:
                    np.testing.assert_allclose(pos[k + side], zero[k + side], rtol=1e-8)
            np.testing.assert_allclose(
                pos['D_h_' + side] / zero['D_h_' + side],
                (pos['eps_' + side] / zero['eps_' + side]) / (pos['A_0_' + side] / zero['A_0_' + side]),
                rtol=1e-13,
            )
    with pytest.raises(ValueError):
        sample(1.5)


@pytest.mark.parametrize('dim', [2, 3])
def test_strict_and_co2_cache_separation(dim):
    for fluid in ('air', 'sco2', 'co2'):
        c = cfg(dim, fluid, delta=0.0, layout='', top='Diamond')
        c = replace(c, geometry=replace(c.geometry, L_cell_mm=5.0))
        for desk in (False, True, False):
            trial = replace(c, flags=replace(c.flags, desktop_hx_v1=desk))
            if not desk and fluid != 'co2':
                with pytest.raises(ValueError, match='experimental'):
                    prepare_case(trial, case_id='old')
                continue
            case = prepare_case(trial, case_id='cache')
            meta = (
                case.parameters['df_application']['A']
                if dim == 3
                else case.parameters['flow_inputs']['A']['metadata']
            )
            assert meta['scale_K'] == (1.0 if desk else 0.4)
            if fluid == 'co2':
                assert meta['scale_F'] == (DF['hx']['sf']['sco2']['Diamond'] if desk else 2.5)
    old = replace(c, flags=FeatureFlags(), df_mode='cfd_smooth')
    case = prepare_case(old, case_id='old-co2')
    assert 'desktop_hx_v1' not in case.config_snapshot['flags']
    assert 'calibration_evidence' not in case.parameters


@pytest.mark.parametrize('fluid', ['air', 'water', 'sco2'])
@pytest.mark.parametrize('top', ['Diamond', 'Gyroid'])
def test_speed_windows_only_describe_risk(top, fluid):
    c = cfg(a=fluid, layout='', delta=0.0, top=top)
    low, high = DF['hx']['calibration_u_mps'][fluid][top]
    scales = []
    for u in [
        low - 2e-12,
        low - 5e-13,
        low,
        (low + high) / 2,
        high,
        high + 5e-13,
        high + 2e-12,
        1e-5,
        high * 10,
    ]:
        case = prepare_case(replace(c, fluid_A=replace(c.fluid_A, u_mps=u)), case_id='window')
        row = case.parameters['calibration_evidence']['sides']['A']
        assert row['window_match']['calibration'] == (low - 1e-12 <= u <= high + 1e-12)
        codes = {r['code'] for r in row['reasons']}
        assert ('velocity' in codes) != row['window_match']['calibration']
        assert not {'geometry', 'specimen_clamp'} & codes
        assert 'measurement_unverified' in codes and not row['measured_match']
        scales.append(row['drag']['sF_or_range'])
    assert max(scales) == min(scales)


def test_invalid_input_remains_hard():
    c = cfg(2)
    for speed in (0.0, -1.0, np.inf, np.nan):
        with pytest.raises(ValueError):
            prepare_case(replace(c, fluid_A=replace(c.fluid_A, u_mps=speed)), case_id='invalid')
    with pytest.raises(ValueError):
        prepare_case(
            replace(
                c, geometry=replace(c.geometry, Lz_m=None), fluid_A=replace(c.fluid_A, mass_flow_kg_s=0.002)
            ),
            case_id='no-depth',
        )
    with pytest.raises((RuntimeError, ValueError)):
        prepare_case(replace(c, fluid_A=replace(c.fluid_A, type='sco2', P_in_Pa=1e5)), case_id='bad-pressure')
