from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.case_config import FORMAT, normalize_config, suggest_grid_from_config
from tm1.data_types.compute_config import ComputeConfig
from tm1.physical_models.grid import SHANGHAI_GRID_2D, SHANGHAI_GRID_3D

from .client import HELLO, worker

ROOT = Path(__file__).resolve().parents[3]


def _load_json(rel: str) -> dict:
    return json.loads((ROOT / rel).read_text(encoding='utf-8'))


def _shanghai_template(is_3d: bool) -> dict:
    doc = _load_json('desktop/fixtures/shanghai.json')
    nx, ny, nz = SHANGHAI_GRID_3D if is_3d else SHANGHAI_GRID_2D
    doc['solver'] = {'Nx': nx, 'Ny': ny, 'Nz': nz}
    if is_3d:
        lz = doc['geometry']['Lz_m']
        for key in ('bc_A', 'bc_B'):
            doc[key] = {**doc[key], 'in_z_ctr': lz / 2.0, 'in_z_w': lz, 'out_z_ctr': lz / 2.0, 'out_z_w': lz}
    return doc


def _templates() -> list[tuple[str, dict, int, tuple[int, int, int]]]:
    return [
        ('air-2d', _load_json('examples/cases/air_2d.json'), 2, (121, 28, 1)),
        ('air-3d', _load_json('examples/cases/air_3d.json'), 3, (17, 17, 17)),
        ('shanghai-2d', _shanghai_template(False), 2, (132, 31, 1)),
        ('shanghai-3d', _shanghai_template(True), 3, (53, 24, 24)),
    ]


@pytest.mark.parametrize(('name', 'doc', 'dim', 'rec_grid'), _templates())
def test_templates_normalize_idempotent_and_suggest_exact_grids(name: str, doc: dict, dim: int, rec_grid: tuple[int, int, int]):
    norm = normalize_config(doc)
    assert norm['format'] == FORMAT
    assert norm['dimension'] == dim
    assert norm['geometry_model'] == 'tpms'
    # Original grid counts must be preserved unchanged by normalize_config.
    assert (norm['config']['solver']['Nx'], norm['config']['solver']['Ny'], norm['config']['solver']['Nz']) == (
        doc['solver']['Nx'], doc['solver']['Ny'], doc['solver']['Nz'],
    )
    # Normalization must be strictly idempotent and round-trip through ComputeConfig.from_dict.
    norm2 = normalize_config(norm['config'])
    assert norm2 == norm
    assert ComputeConfig.from_dict(norm['config']).to_dict() == norm['config']
    # Optional flags like air-3d extrap.allow=true and shanghai-2d Lz_m=0.042 are preserved.
    if name == 'air-3d':
        assert norm['config']['extrap']['allow'] is True
    if name == 'shanghai-2d':
        assert norm['config']['geometry']['Lz_m'] == 0.042

    sug = suggest_grid_from_config(doc)
    assert sug['format'] == FORMAT
    assert sug['dimension'] == dim
    assert sug['geometry_model'] == 'tpms'
    assert sug['D_h_m'] > 0.0
    s = sug['config']['solver']
    assert (s['Nx'], s['Ny'], s['Nz']) == rec_grid
    # Suggesting again is stable and changes ONLY solver counts.
    assert normalize_config(sug['config'])['config'] == sug['config']
    assert suggest_grid_from_config(sug['config']) == sug


def test_geometry_model_selection_tpms_vs_co2_regression_values():
    # Blueprint A3 exact regression anchors:
    # 1. Gyroid 6/0.4 mm, 182x42 mm, k_s=16, alpha=0.4: tpms -> 146x34, co2 -> 145x33.
    base2d = _load_json('examples/cases/air_2d.json')
    base2d['geometry'].update({'tpms': 'Gyroid', 'L_cell_mm': 6.0, 't_wall_mm': 0.4, 'k_s_W_mK': 16.0})
    r_tpms = suggest_grid_from_config(base2d)
    assert r_tpms['geometry_model'] == 'tpms'
    assert r_tpms['D_h_m'] == pytest.approx(0.0031264405388665224, rel=0.0, abs=1e-15)
    assert (r_tpms['config']['solver']['Nx'], r_tpms['config']['solver']['Ny'], r_tpms['config']['solver']['Nz']) == (146, 34, 1)

    # Pure sco2/sco2 uses tpms geometry, NOT co2.
    sco2_both = copy.deepcopy(base2d)
    sco2_both['fluid_A'] = {'type': 'sco2', 'u_mps': 0.3, 'T_in_K': 350.0, 'P_in_Pa': 8.0e6}
    sco2_both['fluid_B'] = {'type': 'sco2', 'u_mps': 0.3, 'T_in_K': 320.0, 'P_in_Pa': 8.0e6}
    r_sco2 = suggest_grid_from_config(sco2_both)
    assert r_sco2['geometry_model'] == 'tpms'
    assert r_sco2['D_h_m'] == r_tpms['D_h_m']
    assert (r_sco2['config']['solver']['Nx'], r_sco2['config']['solver']['Ny']) == (146, 34)

    # Either side == co2 triggers shared co2 geometry.
    for side in ('fluid_A', 'fluid_B'):
        doc_co2 = copy.deepcopy(base2d)
        doc_co2[side] = {'type': 'co2', 'u_mps': 0.3, 'T_in_K': 350.0, 'P_in_Pa': 8.0e6}
        r_co2 = suggest_grid_from_config(doc_co2)
        assert r_co2['geometry_model'] == 'co2'
        assert r_co2['D_h_m'] == pytest.approx(0.0031382250686184817, rel=0.0, abs=1e-15)
        assert (r_co2['config']['solver']['Nx'], r_co2['config']['solver']['Ny'], r_co2['config']['solver']['Nz']) == (145, 33, 1)

    # 2. Diamond 6/0.6 mm: tpms -> 218x50, co2 -> 219x51.
    dia = copy.deepcopy(base2d)
    dia['geometry'].update({'tpms': 'Diamond', 'L_cell_mm': 6.0, 't_wall_mm': 0.6})
    d_tpms = suggest_grid_from_config(dia)
    assert (d_tpms['config']['solver']['Nx'], d_tpms['config']['solver']['Ny']) == (218, 50)
    dia['fluid_B'] = {'type': 'co2', 'u_mps': 0.3, 'T_in_K': 320.0, 'P_in_Pa': 8.0e6}
    d_co2 = suggest_grid_from_config(dia)
    assert d_co2['geometry_model'] == 'co2'
    assert (d_co2['config']['solver']['Nx'], d_co2['config']['solver']['Ny']) == (219, 51)

    # 3. 3D 60x30x30 mm Gyroid 7/0.6 mm: both 17^3, distinct D_h_m.
    air3d = _load_json('examples/cases/air_3d.json')
    g3_tpms = suggest_grid_from_config(air3d)
    assert g3_tpms['geometry_model'] == 'tpms'
    assert (g3_tpms['config']['solver']['Nx'], g3_tpms['config']['solver']['Ny'], g3_tpms['config']['solver']['Nz']) == (17, 17, 17)
    assert g3_tpms['D_h_m'] == pytest.approx(0.0034387086805555554, rel=0.0, abs=1e-15)
    air3d_co2 = copy.deepcopy(air3d)
    air3d_co2['fluid_A'] = {'type': 'co2', 'u_mps': 0.3, 'T_in_K': 350.0, 'P_in_Pa': 8.0e6}
    g3_co2 = suggest_grid_from_config(air3d_co2)
    assert g3_co2['geometry_model'] == 'co2'
    assert (g3_co2['config']['solver']['Nx'], g3_co2['config']['solver']['Ny'], g3_co2['config']['solver']['Nz']) == (17, 17, 17)
    assert g3_co2['D_h_m'] == pytest.approx(0.0034381638898333894, rel=0.0, abs=1e-15)

    # 4. Air 3D Diamond -> 23^3.
    air3d_dia = copy.deepcopy(air3d)
    air3d_dia['geometry']['tpms'] = 'Diamond'
    g3_dia = suggest_grid_from_config(air3d_dia)
    assert (g3_dia['config']['solver']['Nx'], g3_dia['config']['solver']['Ny'], g3_dia['config']['solver']['Nz']) == (23, 23, 23)


def test_mass_flow_only_fluid_is_preserved_without_ui_velocity_guess():
    doc = _shanghai_template(False)
    del doc['fluid_A']['u_mps']
    doc['fluid_A']['mass_flow_kg_s'] = 0.02276
    norm = normalize_config(doc)
    assert norm['config']['fluid_A']['mass_flow_kg_s'] == 0.02276
    assert normalize_config(norm['config']) == norm

    # Without Lz_m, mass_flow_kg_s must be rejected.
    doc_no_lz = copy.deepcopy(doc)
    doc_no_lz['geometry']['Lz_m'] = None
    with pytest.raises(ProtocolError) as err:
        normalize_config(doc_no_lz)
    assert err.value.data['code'] == 'input.invalid'
    assert err.value.data['details']['field'] == 'geometry.Lz_m'


def _mutate(base: dict, fn) -> dict:
    doc = copy.deepcopy(base)
    fn(doc)
    return doc


@pytest.mark.parametrize(('mutator', 'expected_field'), [
    # Missing required top-level object
    (lambda d: d.pop('solver'), 'solver'),
    (lambda d: d.update({'solver': None}), 'solver'),
    # Legacy domain format rejected before ComputeConfig.from_dict
    (lambda d: d.update({'domain': {'L_dom_m': 0.182, 'H_dom_m': 0.042}}), 'domain'),
    # Unknown top-level / result / env keys
    (lambda d: d.update({'result_id': 'r1'}), 'result_id'),
    (lambda d: d.update({'output_dir': 'C:/tmp'}), 'output_dir'),
    # Retired solver keys rejected (never warn-and-drop)
    (lambda d: d['solver'].update({'alpha_T': 0.7}), 'solver.alpha_T'),
    (lambda d: d['solver'].update({'tol_simple': 1e-5}), 'solver.tol_simple'),
    # Retired research keys
    (lambda d: d.update({'outer_anderson': True}), 'outer_anderson'),
    (lambda d: d.update({'flags': {'port_wall_refine': True}}), 'flags.port_wall_refine'),
    # Bool-as-int / string-as-number / safe int overflow
    (lambda d: d['solver'].update({'Nx': True}), 'solver.Nx'),
    (lambda d: d['solver'].update({'Nx': '20'}), 'solver.Nx'),
    (lambda d: d['solver'].update({'Nx': 2**53}), 'solver.Nx'),
    (lambda d: d['geometry'].update({'L_dom_m': '0.182'}), 'geometry.L_dom_m'),
    (lambda d: d['fluid_A'].update({'T_in_K': True}), 'fluid_A.T_in_K'),
    # Resource caps before building grids
    (lambda d: d['solver'].update({'Nx': 200_001, 'Ny': 1, 'Nz': 1}), 'solver'),
    (lambda d: d['solver'].update({'Nx': 2_000, 'Ny': 1_001, 'Nz': 1}), 'solver'),
    # Desktop uniform symmetric scope limits
    (lambda d: d['geometry'].update({'delta_levelset': 0.1}), 'geometry.delta_levelset'),
    (lambda d: d['geometry'].update({'L_cell_mm': 6.0, 't_wall_mm': 3.0}), 'geometry.t_wall_mm'),
    (lambda d: d.update({'zones': {'enabled': True}}), 'zones.enabled'),
    (lambda d: d.update({'zones': {'enabled': False, 'axis': 'x'}}), 'zones.axis'),
    (lambda d: d.update({'zones': {'enabled': False, 'grid': {'cells': []}}}), 'zones.grid'),
    (lambda d: d.update({'df_mode': 'experimental'}), 'df_mode'),
    (lambda d: d.update({'sco2_nu': {'mode': 'experimental'}}), 'sco2_nu.mode'),
    (lambda d: d.update({'sco2_nu': {'alpha_G': 1.1}}), 'sco2_nu.alpha_G'),
    (lambda d: d.update({'flags': {'per_cell_hx_transfer': True}}), 'flags.per_cell_hx_transfer'),
    (lambda d: d.update({'flags': {'fixed_port_x_cells': [4, 4, 4, 4, 4]}}), 'flags.fixed_port_x_cells'),
    (lambda d: d.update({'envelope_mode': 'ignore'}), 'envelope_mode'),
    # Missing flow target
    (lambda d: d['fluid_A'].pop('u_mps'), 'fluid_A.u_mps'),
    # 2D z-port / 3D missing Lz_m
    (lambda d: d['bc_A'].update({'in_z_ctr': 0.01, 'in_z_w': 0.02}), 'bc_A.in_z_ctr'),
    (lambda d: d['solver'].update({'Nz': 4}), 'geometry.Lz_m'),
    # Air pressure >= 10 MPa preserves diagnostic causes & side
    (lambda d: d['fluid_A'].update({'P_in_Pa': 10.0e6}), 'fluid_A.P_in_Pa'),
    # sCO2 pressure out of range preserves bounds
    (lambda d: d['fluid_A'].update({'type': 'sco2', 'T_in_K': 350.0, 'P_in_Pa': 20.0e6}), 'fluid_A.P_in_Pa'),
])
def test_strict_rejection_cases(mutator, expected_field: str):
    doc = _mutate(_load_json('examples/cases/air_2d.json'), mutator)
    for fn in (normalize_config, suggest_grid_from_config):
        with pytest.raises(ProtocolError) as err:
            fn(doc)
        assert err.value.number == -32000
        assert err.value.data['code'] == 'input.invalid'
        assert err.value.data['details']['field'] == expected_field


def test_3d_specific_strict_rejections():
    air3d = _load_json('examples/cases/air_3d.json')
    # 3D uniform_inlet_2d rejected
    d1 = _mutate(air3d, lambda d: d['bc_A'].update({'uniform_inlet_2d': True}))
    with pytest.raises(ProtocolError) as e1:
        normalize_config(d1)
    assert e1.value.data['details']['field'] == 'bc_A.uniform_inlet_2d'

    # 3D incomplete second transverse pair rejected
    d2 = _mutate(air3d, lambda d: d['bc_B'].update({'in_z_ctr': 0.015, 'in_z_w': None}))
    with pytest.raises(ProtocolError) as e2:
        normalize_config(d2)
    assert e2.value.data['details']['field'] == 'bc_B.in_z_w'

    # Non-temperature_sou enthalpy_algorithm rejected in both 2D and 3D
    for base_doc in (_load_json('examples/cases/air_2d.json'), air3d):
        d3 = _mutate(base_doc, lambda d: d['solver'].update({'enthalpy_algorithm': 'legacy_h_fou'}))
        for fn in (normalize_config, suggest_grid_from_config):
            with pytest.raises(ProtocolError) as e3:
                fn(d3)
            assert e3.value.data['details']['field'] == 'solver.enthalpy_algorithm'

    # Model-h + EOS controls rejected with exact first conflicting field
    d4 = _mutate(air3d, lambda d: d['solver'].update({'model_h_temperature_tol_K': 0.01, 'ltne_enthalpy_outer': 4}))
    for fn in (normalize_config, suggest_grid_from_config):
        with pytest.raises(ProtocolError) as e4:
            fn(d4)
        assert e4.value.data['details']['field'] == 'solver.model_h_temperature_tol_K'


def test_a11_m1_real_field_safe_integer_boundaries(tmp_path: Path):
    """A1.1-M1: Exact ±(2^53-1) accepted on real fields; ±2^53 and ±(2^53+1) rejected on both RPCs."""
    air2d = _load_json('examples/cases/air_2d.json')
    safe_pos = (1 << 53) - 1
    safe_neg = -safe_pos

    with worker(tmp_path) as client:
        # Safe boundary integers accepted without precision loss.
        ok_pos = _mutate(air2d, lambda d: d['geometry'].update({'k_s_W_mK': safe_pos}))
        assert client.call('case.normalize_config', {'config': ok_pos})['config']['geometry']['k_s_W_mK'] == float(safe_pos)

        ok_neg = _mutate(air2d, lambda d: d['bc_A'].update({'in_ctr': safe_neg, 'in_w': 0.0, 'out_w': 0.0}))
        assert client.call('case.normalize_config', {'config': ok_neg})['config']['bc_A']['in_ctr'] == float(safe_neg)

        # Unsafe integer literals rejected on both RPCs with exact field path.
        unsafe_cases = [
            ('geometry.k_s_W_mK', lambda d, v: d['geometry'].update({'k_s_W_mK': v}), (1 << 53, (1 << 53) + 1)),
            ('solver.outer_tol_K', lambda d, v: d['solver'].update({'outer_tol_K': v}), (1 << 53, (1 << 53) + 1)),
            ('fluid_B.u_mps', lambda d, v: d['fluid_B'].update({'u_mps': v}), (1 << 53, (1 << 53) + 1)),
            ('bc_A.in_ctr', lambda d, v: d['bc_A'].update({'in_ctr': v, 'in_w': 0.0, 'out_w': 0.0}),
             (1 << 53, (1 << 53) + 1, -(1 << 53), -((1 << 53) + 1))),
        ]
        for field_path, mut, values in unsafe_cases:
            for val in values:
                doc = _mutate(air2d, lambda d, m=mut, x=val: m(d, x))
                for method in ('case.normalize_config', 'case.suggest_grid_from_config'):
                    err = client.response(client.send(method, {'config': doc}))['error']
                    assert (err['code'], err['data']['code']) == (-32000, 'input.invalid')
                    assert err['data']['details']['field'] == field_path
        assert client.call('sys.shutdown', {}) == {}


def test_a11_m2_solver_fluid_enthalpy_route_coupling():
    """A1.1-M2: Reject incompatible fluid + model_h / EOS solver combinations on both RPCs."""
    air2d = _load_json('examples/cases/air_2d.json')
    air3d = _load_json('examples/cases/air_3d.json')

    # 1. Air/water 2D rejects explicit EOS controls & require_enthalpy_update_on_temperature.
    for key, val in (('ltne_enthalpy_outer', 4), ('require_enthalpy_update_on_temperature', True)):
        doc = _mutate(air2d, lambda d, k=key, v=val: d['solver'].update({k: v}))
        for fn in (normalize_config, suggest_grid_from_config):
            with pytest.raises(ProtocolError) as err:
                fn(doc)
            assert err.value.number == -32000
            assert err.value.data['code'] == 'input.invalid'
            assert err.value.data['details']['field'] == f'solver.{key}'

    # Positive control: air/water 2D accepts model_h controls; sCO2 2D accepts EOS controls.
    ok_2d_mh = _mutate(air2d, lambda d: d['solver'].update({'model_h_max_iterations': 10}))
    assert normalize_config(ok_2d_mh)['config']['solver']['model_h_max_iterations'] == 10
    assert suggest_grid_from_config(ok_2d_mh)['config']['solver']['model_h_max_iterations'] == 10

    ok_2d_eos = _mutate(air2d, lambda d: (
        d['fluid_A'].update({'type': 'sco2', 'u_mps': 0.3, 'T_in_K': 350.0, 'P_in_Pa': 8.0e6}),
        d['solver'].update({'ltne_enthalpy_outer': 4, 'require_enthalpy_update_on_temperature': True}),
    ))
    assert normalize_config(ok_2d_eos)['geometry_model'] == 'tpms'
    assert suggest_grid_from_config(ok_2d_eos)['geometry_model'] == 'tpms'

    # 2. Real-gas (sco2/co2 on either A or B) rejects model_h_* in both 2D and 3D with exact field.
    for base in (air2d, air3d):
        for side in ('fluid_A', 'fluid_B'):
            for ftype in ('sco2', 'co2'):
                for key, val in (('model_h_max_iterations', 10), ('model_h_temperature_tol_K', 0.01)):
                    doc = _mutate(base, lambda d, s=side, ft=ftype, k=key, v=val: (
                        d[s].update({'type': ft, 'u_mps': 0.3, 'T_in_K': 350.0, 'P_in_Pa': 8.0e6}),
                        d['solver'].update({k: v}),
                    ))
                    for fn in (normalize_config, suggest_grid_from_config):
                        with pytest.raises(ProtocolError) as err:
                            fn(doc)
                        assert err.value.number == -32000
                        assert err.value.data['code'] == 'input.invalid'
                        assert err.value.data['details']['field'] == f'solver.{key}'

    # Positive control: air 3D accepts model_h controls; sco2 3D accepts EOS controls while keeping geometry_model=tpms.
    ok_3d_mh = _mutate(air3d, lambda d: d['solver'].update({'model_h_max_iterations': 10}))
    assert normalize_config(ok_3d_mh)['config']['solver']['model_h_max_iterations'] == 10
    ok_3d_eos = _mutate(air3d, lambda d: (
        d['fluid_B'].update({'type': 'sco2', 'u_mps': 0.3, 'T_in_K': 350.0, 'P_in_Pa': 8.0e6}),
        d['solver'].update({'ltne_enthalpy_outer': 4}),
    ))
    assert normalize_config(ok_3d_eos)['geometry_model'] == 'tpms'


def test_worker_rpc_normalize_and_suggest_strict_protocol(tmp_path: Path):
    air2d = _load_json('examples/cases/air_2d.json')
    with worker(tmp_path) as client:
        hello = client.call('protocol.hello', HELLO)
        assert 'case.normalize_config' in hello['operations']
        assert 'case.suggest_grid_from_config' in hello['operations']

        # Strict parameter checks (-32602 protocol.invalid_arguments)
        for method in ('case.normalize_config', 'case.suggest_grid_from_config'):
            missing = client.response(client.send(method, {}))['error']
            assert (missing['code'], missing['data']['code']) == (-32602, 'protocol.invalid_arguments')
            extra = client.response(client.send(method, {'config': air2d, 'extra': 1}))['error']
            assert (extra['code'], extra['data']['code']) == (-32602, 'protocol.invalid_arguments')
            non_obj = client.response(client.send(method, {'config': [1, 2]}))['error']
            assert (non_obj['code'], non_obj['data']['code']) == (-32602, 'protocol.invalid_arguments')

        # Valid calls over real Worker wire
        norm = client.call('case.normalize_config', {'config': air2d})
        assert norm['format'] == FORMAT and norm['dimension'] == 2 and norm['geometry_model'] == 'tpms'
        assert norm['config']['solver']['Nx'] == 20 and norm['config']['solver']['Ny'] == 40

        sug = client.call('case.suggest_grid_from_config', {'config': air2d})
        assert sug['format'] == FORMAT and sug['dimension'] == 2 and sug['geometry_model'] == 'tpms'
        assert (sug['config']['solver']['Nx'], sug['config']['solver']['Ny'], sug['config']['solver']['Nz']) == (121, 28, 1)

        # Native diagnostic details preserved on wire (air P >= 10 MPa)
        bad_air = _mutate(air2d, lambda d: d['fluid_A'].update({'P_in_Pa': 12.0e6}))
        err = client.response(client.send('case.normalize_config', {'config': bad_air}))['error']
        assert (err['code'], err['data']['code']) == (-32000, 'input.invalid')
        assert err['data']['details']['field'] == 'fluid_A.P_in_Pa'
        assert err['data']['details']['side'] == 'A'
        assert 'causes' in err['data']['details']

        assert client.call('sys.shutdown', {}) == {}
