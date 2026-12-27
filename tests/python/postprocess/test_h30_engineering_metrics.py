"""Verify H30 paper-grade engineering metrics across 2D, 3D, real fluids, and legacy archives."""
from __future__ import annotations

import math
from pathlib import Path

import pytest

from tm1.compute import compute
from tm1.data_types.compute_config import ComputeConfig
from tm1.data_types.field_result import FieldResult
from tm1.data_types.metric_spec import H30_ENGINEERING_METRICS, MetricSpec, full_metric_version
from tm1.file_io.metrics_io import load_metrics, save_metrics
from tm1.file_io.result_io import load_result, save_result
from tm1.postprocess.api import evaluate
from tm1.run_control.module_ports import RunControl

NATIVE_SOLVER = Path(__file__).resolve().parents[3] / 'native' / 'lib' / 'windows-x64' / '_tm1_solver.pyd'


def _control(threads: int = 4) -> RunControl:
    if NATIVE_SOLVER.is_file():
        return RunControl(cpu_threads=threads, native_library=str(NATIVE_SOLVER))
    return RunControl(cpu_threads=threads)


def test_h30_metric_spec_registry_and_versions():
    assert len(H30_ENGINEERING_METRICS) == 17
    for name in H30_ENGINEERING_METRICS:
        assert full_metric_version(name) == 'engineering_h30_v1'
    assert MetricSpec('UA', 'W/K', 'engineering_h30_v1').unit == 'W/K'
    assert MetricSpec('UA', 'W/(m K)', 'engineering_h30_v1').unit == 'W/(m K)'
    assert MetricSpec('f_D_A', '1', 'engineering_h30_v1').unit == '1'
    assert MetricSpec('f_F_B', '1', 'engineering_h30_v1').unit == '1'
    with pytest.raises(ValueError):
        MetricSpec('LMTD', 'Pa', 'engineering_h30_v1')
    with pytest.raises(ValueError):
        MetricSpec('U', 'W/K', 'engineering_h30_v1')


@pytest.mark.parametrize('label,cfg_dict,expected_ua_unit', [
    (
        '2d_air_water',
        {
            'geometry': {'tpms': 'Gyroid', 'L_dom_m': 0.06, 'H_dom_m': 0.02, 'L_cell_mm': 4.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0},
            'fluid_A': {'type': 'air', 'T_in_K': 350.0, 'u_mps': 10.0, 'P_in_Pa': 101325.0},
            'fluid_B': {'type': 'water', 'T_in_K': 300.0, 'u_mps': 0.15, 'P_in_Pa': 150000.0},
            'bc_A': {'dir': 0}, 'bc_B': {'dir': 1}, 'solver': {'Nx': 12, 'Ny': 6, 'Nz': 1},
        },
        'W/(m K)',
    ),
    (
        '3d_air_air_parallel',
        {
            'geometry': {'tpms': 'Diamond', 'L_dom_m': 0.04, 'H_dom_m': 0.02, 'Lz_m': 0.02, 'L_cell_mm': 4.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0},
            'fluid_A': {'type': 'air', 'T_in_K': 360.0, 'u_mps': 8.0, 'P_in_Pa': 101325.0},
            'fluid_B': {'type': 'air', 'T_in_K': 300.0, 'u_mps': 8.0, 'P_in_Pa': 101325.0},
            'bc_A': {'dir': 0}, 'bc_B': {'dir': 0}, 'solver': {'Nx': 8, 'Ny': 5, 'Nz': 5},
        },
        'W/K',
    ),
    (
        '3d_sco2_water',
        {
            'geometry': {'tpms': 'Gyroid', 'L_dom_m': 0.04, 'H_dom_m': 0.02, 'Lz_m': 0.02, 'L_cell_mm': 4.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0},
            'fluid_A': {'type': 'sco2', 'T_in_K': 360.0, 'u_mps': 0.5, 'P_in_Pa': 8500000.0},
            'fluid_B': {'type': 'water', 'T_in_K': 300.0, 'u_mps': 0.15, 'P_in_Pa': 150000.0},
            'bc_A': {'dir': 0}, 'bc_B': {'dir': 1}, 'solver': {'Nx': 8, 'Ny': 5, 'Nz': 5},
        },
        'W/K',
    ),
])
def test_h30_real_solver_identities_and_roundtrip(tmp_path, label, cfg_dict, expected_ua_unit):
    cfg = ComputeConfig.from_dict(cfg_dict)
    _, result, perf = compute(cfg, case_id=f'h30-{label}', control=_control())
    assert 'engineering_evidence' in result.metadata
    for name in H30_ENGINEERING_METRICS:
        m = perf.metrics[name]
        assert m.status == 'available', f'{label}: {name} -> {m.status} ({m.reason})'
        assert m.spec.definition_version == 'engineering_h30_v1'
        assert m.value is not None and math.isfinite(m.value) and m.value > 0.0

    assert perf.metrics['UA'].spec.unit == expected_ua_unit
    assert perf.metrics['f_D_A'].value == 4.0 * perf.metrics['f_F_A'].value
    assert perf.metrics['f_D_B'].value == 4.0 * perf.metrics['f_F_B'].value
    assert 0.0 < perf.metrics['effectiveness'].value <= 1.0
    assert math.isclose(
        perf.metrics['UA'].value,
        perf.metrics['Q'].value / perf.metrics['LMTD'].value,
        rel_tol=1e-12,
    )
    # Check parallel-flow vs counter-flow LMTD formula directly.
    ev = result.metadata['engineering_evidence']
    t_in_a = ev['sides']['A']['inlet_temperature_K']
    t_in_b = ev['sides']['B']['inlet_temperature_K']
    t_out_a = perf.metrics['T_out_A'].value
    t_out_b = perf.metrics['T_out_B'].value
    parallel = ev['sides']['A']['direction'] == ev['sides']['B']['direction']
    dt1 = (t_in_a - t_in_b) if parallel else (t_in_a - t_out_b)
    dt2 = (t_out_a - t_out_b) if parallel else (t_out_a - t_in_b)
    expected_lmtd = (dt1 - dt2) / math.log(dt1 / dt2)
    assert math.isclose(perf.metrics['LMTD'].value, expected_lmtd, rel_tol=1e-12)

    # HDF5 + metrics.json persistence round-trip must preserve every H30 metric exactly.
    h5_path = tmp_path / f'{label}.h5'
    json_path = tmp_path / f'{label}_metrics.json'
    save_result(result, h5_path)
    save_metrics(perf, json_path)
    reloaded_result = load_result(h5_path)
    reloaded_perf = load_metrics(json_path)
    re_eval = evaluate(reloaded_result)
    for name in H30_ENGINEERING_METRICS:
        assert reloaded_perf.metrics[name] == perf.metrics[name]
        assert re_eval.metrics[name].value == perf.metrics[name].value


def test_h30_legacy_result_without_engineering_evidence_stays_compatible():
    cfg = ComputeConfig.from_dict({
        'geometry': {'tpms': 'Gyroid', 'L_dom_m': 0.04, 'H_dom_m': 0.02, 'L_cell_mm': 4.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0},
        'fluid_A': {'type': 'air', 'T_in_K': 350.0, 'u_mps': 10.0, 'P_in_Pa': 101325.0},
        'fluid_B': {'type': 'water', 'T_in_K': 300.0, 'u_mps': 0.15, 'P_in_Pa': 150000.0},
        'bc_A': {'dir': 0}, 'bc_B': {'dir': 1}, 'solver': {'Nx': 10, 'Ny': 5, 'Nz': 1},
    })
    _, result, perf_with = compute(cfg, case_id='h30-legacy', control=_control())
    legacy_meta = {k: v for k, v in result.metadata.items() if k != 'engineering_evidence'}
    legacy_result = FieldResult(
        result_id=result.result_id, case_id=result.case_id,
        backend_id=result.backend_id, backend_version=result.backend_version,
        grid=result.grid, fields=result.fields, field_metadata=result.field_metadata,
        model_refs=result.model_refs, boundary_fluxes=result.boundary_fluxes,
        pressure_evidence=result.pressure_evidence, run_status=result.run_status,
        metadata=legacy_meta,
    )
    legacy_perf = evaluate(legacy_result)
    assert legacy_perf.qualification['design'] == perf_with.qualification['design']
    for name in H30_ENGINEERING_METRICS:
        assert legacy_perf.metrics[name].status == 'insufficient_data'
        assert legacy_perf.metrics[name].value is None
