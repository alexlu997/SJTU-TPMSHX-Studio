import json
import os
from pathlib import Path

import pytest
from tm1.applications.worker.case_config import decode_desktop_config, normalize_config
from tm1.compute import compute
from tm1.cpp_interface import full_3d_stage as stage
from tm1.run_control.module_ports import RunControl


def heos_case(steps, outer, shape=(16, 16, 16), swap=False, coupled=None):
    path = Path(__file__).resolve().parents[3] / 'desktop/fixtures/templates.json'
    d = json.loads(path.read_text(encoding='utf-8'))[1]['config']
    d['geometry'].update(tpms='Gyroid', L_dom_m=.06, H_dom_m=.03, Lz_m=.03,
                         L_cell_mm=7., t_wall_mm=.6, k_s_W_mK=16., delta_levelset=0.)
    d['solver'].update(Nx=16, Ny=16, Nz=16, max_outer_ltne=outer, max_iter_simple=5000,
                       outer_tol_K=.001, enthalpy_algorithm='temperature_sou',
                       enthalpy_temperature_tol_K=1e-8, ltne_enthalpy_outer=steps,
                       ltne_enthalpy_equation_energy_tol=1e-10)
    d['fluid_A'].update(type='water', u_mps=.1, T_in_K=350., P_in_Pa=2e6, mass_flow_kg_s=None)
    d['fluid_B'].update(type='sco2', u_mps=.3, T_in_K=320., P_in_Pa=12e6, mass_flow_kg_s=None)
    d['bc_A'] = dict(dir=0, in_ctr=.015, in_w=.03, out_ctr=.015, out_w=.03)
    d['bc_B'] = dict(dir=3, in_ctr=.03, in_w=.06, out_ctr=.03, out_w=.06)
    d['extrap']['allow'] = False
    d['solver'].update(zip(('Nx', 'Ny', 'Nz'), shape, strict=True))
    if swap:
        d['fluid_A'], d['fluid_B'] = d['fluid_B'], d['fluid_A']
    if coupled is not None:
        d['solver']['ltne_enthalpy_coupled_energy_tol'] = coupled
    return decode_desktop_config(normalize_config(d)['config'])[0]


@pytest.mark.parametrize('steps', [2, 3])
def test_exact_heos_last_step(monkeypatch, steps):
    seen = {}
    original = stage.copy_result

    def capture(raw, *args, **kwargs):
        last = raw['outer'][-1]['true_h']
        seen.update(stop=last['stop'], ratio=last['audit']['equation_ratio'],
                    tol=raw['last_settings']['equation_energy_tolerance'],
                    thermal=bool(raw['thermal_ok']), converged=bool(raw['converged']))
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(stage, 'copy_result', capture)
    ctrl = RunControl(cpu_threads=16, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    _, result, metrics = compute(heos_case(steps, 5), case_id='review', control=ctrl)
    assert seen['tol'] == 1e-10
    assert bool(result.run_status['converged']) == seen['converged']
    if steps == 2:
        assert seen['ratio'] > seen['tol']
        assert seen['stop'] == 2
        assert not seen['thermal'] and not seen['converged']
        assert metrics.qualification['design']['status'] != 'eligible'
    else:
        assert seen['ratio'] <= seen['tol']
        assert seen['stop'] == 0
        assert seen['thermal'] and seen['converged']
        assert metrics.qualification['physical']['status'] == 'passed'
