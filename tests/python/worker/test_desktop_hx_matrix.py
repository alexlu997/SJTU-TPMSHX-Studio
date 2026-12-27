"""Run the four-fluid matrix with both forms of the inlet constraint."""

from dataclasses import replace
from itertools import product

import numpy as np
import pytest
from tm1.data_types.persistence_validation import validate_result
from tm1.data_types.compute_config import (
    ComputeConfig,
    FluidConfig,
    GeometryConfig,
    PartialBCConfig,
    SolverConfig,
    ZoneInputConfig,
)
from tm1.preprocess.desktop_hx import desktop_config
from tm1.compute import compute
from tm1.preprocess.api import prepare_inlet_mass_capacities
from tm1.run_control.module_ports import RunControl
import os


def control():
    return RunControl(cpu_threads=1, native_library=os.environ.get('TPMSHX_NATIVE_SOLVER_EXTENSION'))


def cfg(dim=3, a='air', f='water', delta=0.12, layout='XY', top='Gyroid'):
    def side(fluid, hot):
        speed, pressure = dict(
            air=(8.0, 2e5), water=(0.1, 2e6), sco2=(0.3, 12e6), co2=(0.35, 8e6 if hot else 5e6)
        )[fluid]
        return FluidConfig(type=fluid, u_mps=speed, T_in_K=350.0 if hot else 320.0, P_in_Pa=pressure)

    controls = dict(
        n_ctrl_x=2,
        n_ctrl_y=2,
        symmetric_y=False,
        spline_order=1,
        L_bounds=[4.0, 8.0],
        t_bounds=[0.3, 0.6],
        x_decision=[5.0, 6.0, 7.0, 8.0, 0.31, 0.4, 0.5, 0.58],
    )
    if layout == 'XYZ':
        controls.update(
            n_ctrl_z=2,
            x_decision=[5.0, 6.0, 7.0, 8.0, 6.0, 6.5, 7.0, 7.5, 0.3, 0.4, 0.5, 0.6, 0.4, 0.5, 0.45, 0.42],
        )
    return desktop_config(
        ComputeConfig(
            geometry=GeometryConfig(tpms=top, L_dom_m=0.06, H_dom_m=0.03, Lz_m=0.03, delta_levelset=delta),
            solver=SolverConfig(Nx=8, Ny=6, Nz=4 if dim == 3 else 1, max_iter_simple=5000),
            fluid_A=side(a, True),
            fluid_B=side(f, False),
            bc_A=PartialBCConfig(dir=0, in_ctr=0.015, in_w=0.03, out_ctr=0.015, out_w=0.03),
            bc_B=PartialBCConfig(dir=3, in_ctr=0.03, in_w=0.06, out_ctr=0.03, out_w=0.06),
            zones=ZoneInputConfig(enabled=True, axis='continuous', config=controls)
            if layout
            else ZoneInputConfig(),
        )
    )


FLUIDS = ('air', 'water', 'sco2', 'co2')


@pytest.mark.parametrize('dim,layout', [(2, ''), (2, 'XY'), (3, ''), (3, 'XY'), (3, 'XYZ')])
@pytest.mark.parametrize('delta', [0.0, 0.12])
@pytest.mark.parametrize('top', ['Diamond', 'Gyroid'])
@pytest.mark.parametrize('a,f', list(product(FLUIDS, repeat=2)))
def test_full_matrix(dim, layout, delta, top, a, f):
    config = cfg(dim, a, f, delta, layout, top)
    caps = prepare_inlet_mass_capacities(config)
    ctrl = control()
    fixed = replace(
        config,
        **{
            'fluid_' + label: replace(side, mass_flow_kg_s=side.u_mps * caps[label])
            for label, side in zip('AB', (config.fluid_A, config.fluid_B), strict=True)
        },
    )
    duties = []
    for input_config in (config, fixed):
        case, result, metrics = compute(input_config, control=ctrl)
        validate_result(result)
        assert result.run_status['converged']
        assert metrics.qualification['physical']['passed'] is True
        assert metrics.qualification['design']['eligible'] is False
        assert metrics.qualification['exploratory_scorable'] is True
        record = result.metadata['calibration_evidence']
        assert record['stage'] == 'solved'
        assert record['overall']['status'] == 'extrapolated'
        for label, side in zip('AB', (config.fluid_A, config.fluid_B), strict=True):
            row = record['sides'][label]
            assert row['resolved_u_mps'] == pytest.approx(side.u_mps, rel=1e-11)
            assert row['thermal']['applied'] == (side.type == 'sco2')
            codes = {item['code'] for item in row['reasons']}
            assert 'measurement_unverified' in codes
            assert ('fluid_transfer' in codes) == (side.type == 'co2')
            assert ('asymmetry' in codes) == bool(delta)
            assert ('continuous_field' in codes) == bool(layout)
            assert row['drag']['pressure_multiplier_applied'] is False
            assert case.parameters['df_application'][label]['scale_K'] == 1.0
        design = case.design_fields
        np.testing.assert_allclose(design['eps_A'] + design['eps_B'], design['eps_arr'], rtol=1e-14)
        duties.append(metrics.metrics['Q'].value)
    assert duties[0] == pytest.approx(duties[1], rel=1e-6)
