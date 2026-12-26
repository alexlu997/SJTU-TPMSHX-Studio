import json
import os
from pathlib import Path

import numpy as np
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


@pytest.mark.parametrize('shape', [(21, 15, 13), (16, 16, 16)])
@pytest.mark.parametrize('swap', [False, True])
def test_strict_gates(monkeypatch, shape, swap):
    seen = []
    original = stage.copy_result

    def capture(raw, *args, **kwargs):
        for row in raw['outer']:
            result = row['true_h']
            if result['stop'] == 0:
                assert result['audit']['equation_ratio'] <= 1e-10
                assert result['audit']['coupled_ratio'] <= 1e-9
        seen.append(len(raw['outer']))
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(stage, 'copy_result', capture)
    ctrl = RunControl(cpu_threads=16, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    compute(heos_case(3, 5, shape, swap, 1e-9), control=ctrl)
    assert seen and seen[0] > 0


def _compare_capture(direct, resumed):
    for key in (*stage._DETACHED_KEYS, 'last_settings', 'outer'):
        np.testing.assert_equal(direct[key], resumed[key], err_msg=key)
    for left, right in zip(direct['flow'], resumed['flow'], strict=True):
        for key in ('legacy', 'pressure', 'density_real'):
            np.testing.assert_equal(left[key], right[key])
        for key in ('iterations', 'converged', 'final_res_mom', 'final_res_mass_local',
                    'final_res_mass_global', 'outlet_backflow_frac'):
            assert left['last'][key] == right['last'][key]
    fields = direct['evidence']['fields']
    assert fields and fields.keys() == resumed['evidence']['fields'].keys()
    for key, values in fields.items():
        assert values.tobytes() == resumed['evidence']['fields'][key].tobytes(), key


@pytest.mark.parametrize('relaxed', [False, True])
def test_resume_active_thermal(monkeypatch, relaxed, tmp_path):
    from tm1.data_types.solver_checkpoint import SolverCheckpoint
    from tm1.file_io.solver_checkpoint_io import load_solver_checkpoint, save_solver_checkpoint

    init = stage.StageDriver.__init__
    original = stage.copy_result
    reference = []
    prepared = []

    def install(driver, *args, **kwargs):
        init(driver, *args, **kwargs)
        typ = driver.run_type

        def replay(*params):
            direct = typ(*params)
            target = (0, 1, 8) if relaxed else (3, 2, 8)
            outer, inner, saved = -1, 0, None
            try:
                while direct.phase not in (3, 4, 5):
                    before = direct.phase
                    after = direct.advance()
                    if before == 1 and after == 8:
                        outer, inner = outer + 1, 0
                    if before == 8:
                        inner += 1
                    if (outer, inner, after) == target:
                        saved = direct.snapshot()
                reference.append(direct.take_result(False))
            finally:
                direct.close()
            assert saved is not None
            prefix = 'state.thermal.value.'
            assert bool(saved[prefix + 'strict'][0]) is not relaxed
            assert bool(saved[prefix + 'enthalpy.value.exact_heos_locked'][0]) is not relaxed
            assert list(saved[prefix + 'enthalpy.value.table_enabled']) == [False, relaxed]
            for field in ('strict', 'enthalpy.value.table_enabled', 'enthalpy.value.exact_heos_locked'):
                broken = dict(saved)
                broken[prefix + field] = saved[prefix + field] ^ 1
                with pytest.raises(driver.module.VolumeError):
                    typ(*params[:-1], broken)
            case = prepared[0]
            path = tmp_path / 'checkpoint.h5'
            save_solver_checkpoint(SolverCheckpoint(str(tmp_path / 'case.h5'), case.case_id,
                                                    case.model_refs, saved, 'full_3d_continuation_v1'), path)
            return typ(*params[:-1], stage.stage_capture.state_dict(load_solver_checkpoint(path).native_state))

        driver.run_type = replay

    def compare(raw, *args, **kwargs):
        _compare_capture(reference[0], raw)
        if not relaxed:
            assert len(raw['outer']) == 4 and raw['converged']
        return original(raw, *args, **kwargs)

    run = stage.run_stage

    def remember(driver, case, *args, **kwargs):
        prepared.append(case)
        return run(driver, case, *args, **kwargs)

    monkeypatch.setattr(stage, 'run_stage', remember)
    monkeypatch.setattr(stage.StageDriver, '__init__', install)
    monkeypatch.setattr(stage, 'copy_result', compare)
    ctrl = RunControl(cpu_threads=16, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    compute(heos_case(3, 4, (32, 32, 16) if relaxed else (16, 16, 16)), control=ctrl)
    assert len(reference) == 1
