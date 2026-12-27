"""Pure postprocess contracts for H30 engineering metrics (Ubuntu minimal-postprocess safe)."""
from __future__ import annotations

import math

import numpy as np
import pytest

from tm1.data_types.field_result import FieldResult
from tm1.data_types.metric_spec import (
    H30_ENGINEERING_METRICS,
    METRIC_KINDS,
    MetricSpec,
    full_metric_version,
)
from tm1.postprocess.api import evaluate


def _synthetic_2d_result(*, dir_a: int = 0, dir_b: int = 1, max_h_valid: bool = True,
                         max_h_a: float = 70000.0, max_h_b: float = 140000.0,
                         ref_valid: bool = True, include_engineering: bool = True,
                         ev_mutator=None) -> FieldResult:
    """Build a minimal synthetic 2D FieldResult using the native postprocess contract."""
    def balance(q: float):
        return {
            'A': {'physical_boundary_complete': True,
                  'h_faces_W_per_m': (np.array([[q, q], [0., 0.], [q / 2, q / 2]]), np.zeros((2, 3)))},
            'B': {'physical_boundary_complete': True,
                  'h_faces_W_per_m': (np.array([[q / 2, q / 2], [0., 0.], [q, q]]), np.zeros((2, 3)))},
        }

    mass_pos = (np.array([[1., 3.], [1., 3.], [1., 3.]]), np.zeros((2, 3)))
    mass_neg = (np.array([[-1., -3.], [-1., -3.], [-1., -3.]]), np.zeros((2, 3)))
    mass_y_neg = (np.zeros((3, 2)), np.array([[-1., -1., -1.], [-3., -3., -3.]]))
    mass_b = mass_pos if dir_b == 0 else (mass_neg if dir_b == 1 else mass_y_neg)
    p_a = np.array([[100., 100.], [20., 20.]])
    p_b = p_a if dir_b == 0 else (np.array([[20., 20.], [100., 100.]]) if dir_b == 1
                                  else np.array([[20., 100.], [20., 100.]]))
    pressure = {'inlet_gauge_Pa': np.array([100., 200.]), 'outlet_gauge_Pa': np.array([10., 20.]),
                'inlet_fraction': np.array([.25, .75]), 'outlet_fraction': np.array([.5, .5]),
                'outlet_geom_frac': np.array([.3, .9])}

    def _side(direction: int, t_in: float, t_out: float, rho: float, mu: float, k: float, cp: float,
              hv: float, dh_max: float) -> dict:
        return {
            'direction': direction,
            'core_volume_m3': 0.04,
            'wetted_area_m2': 20.0,
            'flow_length_m': 0.2,
            'hydraulic_diameter_m': 0.002,
            'porosity': 0.4,
            'hv_volume_mean_W_m3K': hv,
            'inlet_temperature_K': t_in,
            'outlet_temperature_K': t_out,
            'inlet_pressure_Pa': 101325.0,
            'outlet_pressure_Pa': 101165.0,
            'ref_temperature_K': 0.5 * (t_in + t_out),
            'ref_pressure_Pa': 101245.0,
            'ref_properties_valid': ref_valid,
            'ref_rho_kg_m3': rho if ref_valid else None,
            'ref_mu_Pa_s': mu if ref_valid else None,
            'ref_k_W_mK': k if ref_valid else None,
            'ref_cp_J_kgK': cp if ref_valid else None,
            'ref_pr': (cp * mu / k) if ref_valid else None,
            'max_enthalpy_valid': max_h_valid,
            'max_enthalpy_span_J_kg': dh_max if max_h_valid else None,
        }

    metadata = {
        'dimension': 2,
        'thermal_mode': 'model_h',
        'parameters': {
            'dir_A': dir_a,
            'dir_B': dir_b,
            'boundary_openings': {
                side: {'in_geom_frac': np.array([.25, .75]), 'out_geom_frac': np.array([.3, .9])}
                for side in ('A', 'B')
            },
        },
        'diagnostics': {'richardson_info': {'extrapolated': True}},
    }
    if include_engineering:
        ev = {
            'version': 'engineering_h30_v1',
            'dimension': 2,
            'sides': {
                'A': _side(dir_a, 350.0, 315.0, 1.0, 2e-5, 0.03, 1000.0, 50000.0, max_h_a),
                'B': _side(dir_b, 280.0, 300.0, 2.0, 4e-5, 0.06, 2000.0, 100000.0, max_h_b),
            },
        }
        if ev_mutator is not None:
            ev_mutator(ev)
        metadata['engineering_evidence'] = ev
    return FieldResult(
        result_id='synthetic-h30-2d',
        case_id='synthetic-h30-case',
        backend_id='fixture',
        grid={'dx': np.array([.1, .1]), 'dy': np.array([.1, .1])},
        fields={
            'Ta': np.array([[350., 360.], [300., 320.]]),
            'Tb': np.ones((2, 2)) * 300.,
            'P_report_A': p_a,
            'P_report_B': p_b,
        },
        boundary_fluxes={
            'mass_A': mass_pos,
            'mass_B': mass_b,
            'model_h': balance(10.),
            'fine': {'model_h_balance': balance(13.)},
        },
        pressure_evidence={'A': pressure, 'B': pressure},
        metadata=metadata,
    )


def test_h30_metric_spec_registry_and_versions():
    assert len(H30_ENGINEERING_METRICS) == 17
    for name in H30_ENGINEERING_METRICS:
        assert full_metric_version(name) == 'engineering_h30_v1'
    assert MetricSpec('LMTD', 'K', 'engineering_h30_v1').name == 'LMTD'
    assert MetricSpec('f_D_A', '1', 'engineering_h30_v1').name == 'f_D_A'
    assert 'j_A' not in METRIC_KINDS
    assert 'j_B' not in METRIC_KINDS


def test_h30_counter_parallel_and_cross_flow_identities():
    counter = evaluate(_synthetic_2d_result(dir_a=0, dir_b=1))
    expected_counter = (50.0 - 35.0) / math.log(50.0 / 35.0)
    assert counter.metrics['LMTD'].status == 'available'
    assert math.isclose(counter.metrics['LMTD'].value, expected_counter, rel_tol=1e-12)
    assert counter.metrics['UA'].spec.unit == 'W/(m K)'
    assert math.isclose(counter.metrics['UA'].value, 10.0 / expected_counter, rel_tol=1e-12)
    assert math.isclose(counter.metrics['U'].value, counter.metrics['UA'].value / 20.0, rel_tol=1e-12)
    assert counter.metrics['f_F_A'].value == 0.25 * counter.metrics['f_D_A'].value
    assert counter.metrics['f_F_B'].value == 0.25 * counter.metrics['f_D_B'].value

    parallel = evaluate(_synthetic_2d_result(dir_a=0, dir_b=0))
    expected_parallel = (70.0 - 15.0) / math.log(70.0 / 15.0)
    assert parallel.metrics['LMTD'].status == 'available'
    assert math.isclose(parallel.metrics['LMTD'].value, expected_parallel, rel_tol=1e-12)

    cross = evaluate(_synthetic_2d_result(dir_a=0, dir_b=3))
    assert cross.metrics['LMTD'].status == 'available'
    assert math.isclose(cross.metrics['LMTD'].value, expected_counter, rel_tol=1e-12)


def test_h30_legacy_missing_engineering_evidence_stays_compatible():
    perf = evaluate(_synthetic_2d_result(include_engineering=False))
    assert perf.metrics['Q'].status == 'available'
    for name in H30_ENGINEERING_METRICS:
        assert perf.metrics[name].status == 'insufficient_data'
        assert perf.metrics[name].value is None


def test_h30_missing_max_enthalpy_and_effectiveness_upper_bound():
    # P1-H01: missing exact max enthalpy keeps effectiveness & NTU unavailable while others work.
    no_maxh = evaluate(_synthetic_2d_result(max_h_valid=False))
    assert no_maxh.metrics['effectiveness'].status == 'insufficient_data'
    assert no_maxh.metrics['NTU'].status == 'insufficient_data'
    assert no_maxh.metrics['LMTD'].status == 'available'
    assert no_maxh.metrics['Nu_A'].status == 'available'

    # P1-H02: Q > Q_max marks effectiveness & NTU invalid (never clamped to 1).
    over = evaluate(_synthetic_2d_result(max_h_a=1.0, max_h_b=1.0))
    assert over.metrics['effectiveness'].status == 'invalid'
    assert over.metrics['effectiveness'].value is None
    assert over.metrics['NTU'].status == 'invalid'
    assert over.metrics['NTU'].value is None


@pytest.mark.parametrize('mutation,expected_invalid', [
    ('bad_version', ('LMTD', 'UA', 'U', 'Nu_A', 'f_D_A', 'effectiveness')),
    ('missing_dir_a', ('LMTD', 'UA', 'U', 'NTU')),
    ('string_false_ref', ('Nu_A', 'Re_A', 'f_D_A', 'f_F_A')),
    ('string_false_maxh', ('effectiveness', 'NTU')),
    ('bad_dimension', ('LMTD', 'Nu_A', 'f_D_A')),
    ('huge_dimension', ('LMTD', 'Nu_A', 'f_D_A')),
    ('huge_dir_a', ('LMTD', 'UA', 'U', 'NTU')),
])
def test_h30_strict_engineering_evidence_validation(mutation, expected_invalid):
    """P2-D01/D02: malformed or overflow engineering_evidence fields reject dependent metrics safely."""
    def mutate(ev: dict) -> None:
        if mutation == 'bad_version':
            ev['version'] = 'unknown_v99'
        elif mutation == 'missing_dir_a':
            del ev['sides']['A']['direction']
        elif mutation == 'string_false_ref':
            ev['sides']['A']['ref_properties_valid'] = 'false'
        elif mutation == 'string_false_maxh':
            ev['sides']['A']['max_enthalpy_valid'] = 'false'
        elif mutation == 'bad_dimension':
            ev['dimension'] = 3
        elif mutation == 'huge_dimension':
            ev['dimension'] = 1 << 40
        elif mutation == 'huge_dir_a':
            ev['sides']['A']['direction'] = -(1 << 40)

    perf = evaluate(_synthetic_2d_result(dir_a=0, dir_b=0, ev_mutator=mutate))
    assert perf.metrics['Q'].status == 'available'
    for key in expected_invalid:
        assert perf.metrics[key].status == 'invalid', f'{mutation}: expected {key} invalid'
        assert perf.metrics[key].value is None
    if mutation in ('missing_dir_a', 'huge_dir_a'):
        assert perf.metrics['f_D_A'].status == 'available'
    if mutation == 'string_false_ref':
        assert perf.metrics['h_A_A'].status == 'available'
