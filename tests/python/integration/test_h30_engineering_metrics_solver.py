"""Real-solver integration tests for H30 engineering metrics (2D/3D, sCO2/CO2, HDF5)."""
from __future__ import annotations

from dataclasses import replace
import math

import pytest

from tm1.compute import ComputeConfig, RunControl, compute
from tm1.data_types.metric_spec import H30_ENGINEERING_METRICS
from tm1.file_io.metrics_io import load_metrics, save_metrics
from tm1.file_io.result_io import load_result, save_result
from tm1.postprocess.api import evaluate


def _base_3d_sco2_water() -> dict:
    return {
        'geometry': {
            'tpms': 'Gyroid', 'L_dom_m': 0.04, 'H_dom_m': 0.02, 'Lz_m': 0.02,
            'L_cell_mm': 4.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0,
        },
        'fluid_A': {'type': 'sco2', 'T_in_K': 360.0, 'P_in_Pa': 8.5e6, 'u_mps': 0.5},
        'fluid_B': {'type': 'water', 'T_in_K': 300.0, 'P_in_Pa': 150000.0, 'u_mps': 0.15},
        'bc_A': {'dir': 0}, 'bc_B': {'dir': 1},
        'solver': {'Nx': 8, 'Ny': 5, 'Nz': 5},
    }


def _assert_h30_identities(perf, result, expected_ua_unit: str):
    assert result.run_status['converged'] is True
    assert perf.qualification['design']['requirements']['physical'] is True
    for mass_key in ('mass_imbalance_rel_A', 'mass_imbalance_rel_B'):
        m = perf.metrics[mass_key]
        assert m.status == 'available' and math.isfinite(m.value) and 0.0 <= m.value <= 1e-5
    e_imb = perf.metrics['energy_imbalance_rel']
    assert e_imb.status == 'available' and math.isfinite(e_imb.value) and 0.0 <= e_imb.value <= 1e-3

    ev = result.metadata['engineering_evidence']
    assert ev['version'] == 'engineering_h30_v1'
    assert ev['dimension'] == result.metadata['dimension']
    assert ev['flow_arrangement'] in ('parallel', 'counter', 'cross')
    for key in H30_ENGINEERING_METRICS:
        assert key in perf.metrics, f'missing H30 metric {key}'
        assert perf.metrics[key].spec.definition_version == 'engineering_h30_v1'
        assert perf.metrics[key].status == 'available', (
            f'{key} unavailable: {perf.metrics[key].status} {perf.metrics[key].reason}'
        )
        assert math.isfinite(perf.metrics[key].value)

    assert perf.metrics['UA'].spec.unit == expected_ua_unit
    assert perf.metrics['U'].spec.unit == 'W/(m2 K)'
    assert perf.metrics['LMTD'].value > 0.0
    assert math.isclose(perf.metrics['UA'].value, perf.metrics['Q'].value / perf.metrics['LMTD'].value, rel_tol=1e-12)
    assert 0.0 < perf.metrics['effectiveness'].value <= 1.0 + 1e-6
    assert perf.metrics['NTU'].value > 0.0

    for side in ('A', 'B'):
        s = ev['sides'][side]
        dp = perf.metrics[f'dP_{side}'].value
        p_out = perf.metrics[f'P_out_{side}'].value
        # P1-H03: engineering evidence port pressures match P_out and dP identically.
        assert math.isclose(s['outlet_pressure_Pa'], p_out, rel_tol=1e-11, abs_tol=1e-6)
        assert math.isclose(s['inlet_pressure_Pa'] - s['outlet_pressure_Pa'], dp, rel_tol=1e-11, abs_tol=1e-6)
        assert math.isclose(s['ref_pressure_Pa'], p_out + 0.5 * dp, rel_tol=1e-11, abs_tol=1e-6)

        f_d = perf.metrics[f'f_D_{side}'].value
        f_f = perf.metrics[f'f_F_{side}'].value
        assert f_f == 0.25 * f_d
        assert perf.metrics[f'Re_{side}'].value > 0.0
        assert perf.metrics[f'Nu_{side}'].value > 0.0


@pytest.mark.parametrize('name,cfg_dict,ua_unit', [
    (
        '2d_air_water',
        {
            'geometry': {
                'tpms': 'Gyroid', 'L_dom_m': 0.08, 'H_dom_m': 0.03,
                'L_cell_mm': 5.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0,
            },
            'fluid_A': {'type': 'air', 'T_in_K': 360.0, 'P_in_Pa': 101325.0, 'u_mps': 10.0},
            'fluid_B': {'type': 'water', 'T_in_K': 300.0, 'P_in_Pa': 150000.0, 'u_mps': 0.15},
            'bc_A': {'dir': 0}, 'bc_B': {'dir': 1},
            'solver': {'Nx': 12, 'Ny': 6, 'Nz': 1},
        },
        'W/(m K)',
    ),
    (
        '2d_partial_port_reversed_nonuniform',
        {
            'geometry': {
                'tpms': 'Gyroid', 'L_dom_m': 0.12, 'H_dom_m': 0.04,
                'L_cell_mm': 6.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0,
            },
            'fluid_A': {'type': 'air', 'T_in_K': 370.0, 'P_in_Pa': 101325.0, 'u_mps': 15.0},
            'fluid_B': {'type': 'water', 'T_in_K': 300.0, 'P_in_Pa': 150000.0, 'u_mps': 0.2},
            'bc_A': {'dir': 1, 'in_ctr': 0.02, 'in_w': 0.02, 'out_ctr': 0.02, 'out_w': 0.02},
            'bc_B': {'dir': 3, 'in_ctr': 0.03, 'in_w': 0.03, 'out_ctr': 0.09, 'out_w': 0.03},
            'solver': {'Nx': 16, 'Ny': 8, 'Nz': 1},
        },
        'W/(m K)',
    ),
    (
        '3d_air_air_parallel',
        {
            'geometry': {
                'tpms': 'Diamond', 'L_dom_m': 0.04, 'H_dom_m': 0.02, 'Lz_m': 0.02,
                'L_cell_mm': 4.0, 't_wall_mm': 0.5, 'k_s_W_mK': 16.0,
            },
            'fluid_A': {'type': 'air', 'T_in_K': 380.0, 'P_in_Pa': 101325.0, 'u_mps': 8.0},
            'fluid_B': {'type': 'air', 'T_in_K': 300.0, 'P_in_Pa': 101325.0, 'u_mps': 8.0},
            'bc_A': {'dir': 0}, 'bc_B': {'dir': 0},
            'solver': {'Nx': 8, 'Ny': 5, 'Nz': 5},
        },
        'W/K',
    ),
    ('3d_sco2_water', _base_3d_sco2_water(), 'W/K'),
])
def test_h30_real_solver_identities_and_roundtrip(tmp_path, name, cfg_dict, ua_unit):
    cfg = ComputeConfig.from_dict(cfg_dict)
    _, result, perf = compute(cfg, control=RunControl(cpu_threads=4))
    _assert_h30_identities(perf, result, ua_unit)

    h5_path = tmp_path / f'{name}.h5'
    metrics_path = tmp_path / f'{name}_metrics.json'
    save_result(result, h5_path)
    save_metrics(perf, metrics_path)

    reloaded_result = load_result(h5_path)
    reloaded_perf = evaluate(reloaded_result)
    saved_perf = load_metrics(metrics_path)
    for key in H30_ENGINEERING_METRICS:
        assert math.isclose(reloaded_perf.metrics[key].value, perf.metrics[key].value, rel_tol=1e-12)
        assert math.isclose(saved_perf.metrics[key].value, perf.metrics[key].value, rel_tol=1e-12)


def test_h30_out_of_bounds_enthalpy_endpoint_never_falls_back_to_cp():
    """P1-H01: opposite endpoint outside CO2 model bounds leaves effectiveness/NTU unavailable."""
    cfg_dict = _base_3d_sco2_water()
    cfg_dict['geometry']['L_dom_m'] = 0.08
    cfg_dict['fluid_B']['T_in_K'] = 275.0  # below CO2 280 K model lower bound
    _, result, perf = compute(ComputeConfig.from_dict(cfg_dict), control=RunControl(cpu_threads=4))
    ev = result.metadata['engineering_evidence']
    assert ev['sides']['A']['max_enthalpy_valid'] is False
    assert perf.metrics['effectiveness'].status == 'insufficient_data'
    assert perf.metrics['effectiveness'].value is None
    assert perf.metrics['NTU'].status == 'insufficient_data'
    assert perf.metrics['LMTD'].status == 'available'
    assert perf.metrics['Nu_A'].status == 'available'


def test_h30_near_isothermal_co2_rejects_effectiveness_above_one():
    """P1-H02: near-isothermal CO2 / sCO2 with Q > Q_max marks effectiveness invalid."""
    for fluid, t_a, t_b in (('co2', 320.0, 320.001), ('sco2', 310.0, 310.001)):
        cfg_dict = _base_3d_sco2_water()
        cfg_dict['fluid_A']['type'] = fluid
        cfg_dict['fluid_A']['T_in_K'] = t_a
        cfg_dict['fluid_B']['T_in_K'] = t_b
        _, _, perf = compute(ComputeConfig.from_dict(cfg_dict), control=RunControl(cpu_threads=4))
        assert perf.metrics['effectiveness'].status == 'invalid'
        assert perf.metrics['effectiveness'].value is None
        assert perf.metrics['NTU'].status in ('invalid', 'insufficient_data')
        assert perf.metrics['f_D_A'].status == 'available'


def test_h30_legacy_stripped_real_result_remains_compatible():
    cfg_dict = {
        'geometry': {
            'tpms': 'Gyroid', 'L_dom_m': 0.06, 'H_dom_m': 0.03,
            'L_cell_mm': 5.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0,
        },
        'fluid_A': {'type': 'air', 'T_in_K': 350.0, 'P_in_Pa': 101325.0, 'u_mps': 8.0},
        'fluid_B': {'type': 'water', 'T_in_K': 300.0, 'P_in_Pa': 150000.0, 'u_mps': 0.15},
        'bc_A': {'dir': 0}, 'bc_B': {'dir': 1},
        'solver': {'Nx': 10, 'Ny': 5, 'Nz': 1},
    }
    _, result, _ = compute(ComputeConfig.from_dict(cfg_dict), control=RunControl(cpu_threads=4))
    legacy = replace(result, metadata={k: v for k, v in result.metadata.items() if k != 'engineering_evidence'})
    perf = evaluate(legacy)
    assert perf.metrics['Q'].status == 'available'
    for key in H30_ENGINEERING_METRICS:
        assert perf.metrics[key].status == 'insufficient_data'
        assert perf.metrics[key].value is None
