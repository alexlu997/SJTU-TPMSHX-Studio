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
    path = Path(__file__).resolve().parents[3] / 'tests/python/worker/fixtures/templates_ff8fecfe.json'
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


@pytest.mark.parametrize('shape', [(32, 16, 16), (32, 32, 16), (64, 32, 16)])
def test_cross_thread_active_thermal_chunk_boundaries(monkeypatch, shape):
    from contextlib import closing

    init = stage.StageDriver.__init__
    original = stage.copy_result
    reference = []
    cross_thread_checked = []

    def install(driver, *args, **kwargs):
        init(driver, *args, **kwargs)
        typ = driver.run_type

        def replay(*params):
            saved = None
            with closing(typ(*params)) as direct:
                outer, inner = -1, 0
                while direct.phase not in (3, 4, 5):
                    before = direct.phase
                    after = direct.advance()
                    if before == 1 and after == 8:
                        outer, inner = outer + 1, 0
                    if before == 8:
                        inner += 1
                    if (outer, inner, after) == (0, 1, 8):
                        saved = direct.snapshot()
                reference.append(direct.take_result(False))
            assert saved is not None
            eth_prefix = 'state.thermal.value.enthalpy.value.'
            audit_prefix = eth_prefix + 'result.final_audit.value.'
            for field in ('equation_ratio', 'coupled_ratio'):
                tampered = dict(saved)
                tampered[audit_prefix + field] = np.array(
                    [np.nextafter(float(saved[audit_prefix + field][0]), np.inf)], dtype=np.float64
                )
                with pytest.raises(driver.module.VolumeError):
                    typ(*params[:-1], tampered)
            # P5S-R2: single-field tamper checks on factor, transport, and ordering.
            if eth_prefix + 'factor.value.second_order' in saved:
                for key, mutate in (
                    (eth_prefix + 'factor.value.second_order', lambda v: v ^ 1),
                    (eth_prefix + 'factor_valid', lambda v: v ^ 1),
                    (eth_prefix + 'factor.value.inputs.1', lambda v: v * 1.4),
                    (eth_prefix + 'sides.0.transport.0', lambda v: v * 1.2),
                ):
                    tampered = dict(saved)
                    tampered[key] = mutate(saved[key].copy())
                    with pytest.raises(driver.module.VolumeError):
                        typ(*params[:-1], tampered)
            if shape == (32, 32, 16):
                tampered = dict(saved)
                tampered['control.simple.ordering'] = saved['control.simple.ordering'] ^ 1
                with pytest.raises(driver.module.VolumeError):
                    typ(*params[:-1], tampered)
            for target_threads in (1, 8, 16):
                with closing(typ(*params[:4], target_threads, *params[5:-1], saved)) as moved:
                    assert moved.phase == 8
                    moved.advance()
                cross_thread_checked.append((shape, target_threads))
            if shape == (32, 16, 16):
                with closing(typ(*params[:4], 8, *params[5:-1], saved)) as resumed_8:
                    resumed_8.drive()
                    cap_8 = resumed_8.take_result(False)
                assert cap_8['converged'] == reference[0]['converged']
                np.testing.assert_allclose(cap_8['duty'], reference[0]['duty'], rtol=1e-6, atol=1e-6)
            return typ(*params[:-1], saved)

        driver.run_type = replay

    def compare(raw, *args, **kwargs):
        _compare_capture(reference[0], raw)
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(stage.StageDriver, '__init__', install)
    monkeypatch.setattr(stage, 'copy_result', compare)
    ctrl = RunControl(cpu_threads=16, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    compute(heos_case(3, 2, shape), control=ctrl)
    assert len(reference) == 1
    assert len(cross_thread_checked) == 3


@pytest.mark.slow
@pytest.mark.parametrize('fluid_a,p_in_a,u_in_a', [
    ('sco2', 8.5e6, 0.5),
    ('co2', 8.0e6, 0.4),
])
def test_500k_cross_thread_active_thermal_resume(monkeypatch, fluid_a, p_in_a, u_in_a):
    from contextlib import closing
    from tm1.data_types.compute_config import (
        ComputeConfig,
        FluidConfig,
        GeometryConfig,
        PartialBCConfig,
        SolverConfig,
    )
    from tm1.preprocess.api import prepare_case
    from tm1.solvers.api import run_case

    class _SnapshotsChecked(Exception):
        pass

    cc = ComputeConfig(
        geometry=GeometryConfig(
            tpms='Gyroid', L_dom_m=0.182, H_dom_m=0.042, Lz_m=0.042,
            L_cell_mm=7.0, t_wall_mm=0.5, k_s_W_mK=16.0,
        ),
        fluid_A=FluidConfig(type=fluid_a, u_mps=u_in_a, T_in_K=350.0, P_in_Pa=p_in_a),
        fluid_B=FluidConfig(type='water', u_mps=0.3, T_in_K=300.0, P_in_Pa=0.2e6),
        bc_A=PartialBCConfig(dir=0, in_ctr=0.021, in_w=0.042, out_ctr=0.021, out_w=0.042),
        bc_B=PartialBCConfig(dir=3, in_ctr=0.146, in_w=0.042, out_ctr=0.036, out_w=0.042),
        solver=SolverConfig(Nx=200, Ny=50, Nz=50),
    )
    case = prepare_case(cc, case_id=f'c1_500k_{fluid_a}')
    init = stage.StageDriver.__init__
    verified = []

    def install(driver, *args, **kwargs):
        init(driver, *args, **kwargs)
        typ = driver.run_type

        def inspect_and_check(*params):
            snapshots = {}
            with closing(typ(*params)) as direct:
                outer, inner = -1, 0
                while direct.phase not in (3, 4, 5) and len(snapshots) < 2:
                    before = direct.phase
                    after = direct.advance()
                    if before == 1 and after == 8:
                        outer, inner = outer + 1, 0
                    if before == 8:
                        inner += 1
                    if outer == 0 and inner in (1, 2) and after == 8:
                        snapshots[inner] = direct.snapshot()
            assert set(snapshots) == {1, 2}
            eth_prefix = 'state.thermal.value.enthalpy.value.'
            audit_prefix = eth_prefix + 'result.final_audit.value.'
            for step, saved in snapshots.items():
                for target_threads in (16, 8, 1):
                    with closing(typ(*params[:4], target_threads, *params[5:-1], saved)) as moved:
                        assert moved.phase == 8, (fluid_a, step, target_threads)
                        if step == 1 and target_threads == 8:
                            moved.advance()
                    verified.append((step, target_threads))
                for field in ('equation_ratio', 'coupled_ratio'):
                    tampered = dict(saved)
                    tampered[audit_prefix + field] = np.array(
                        [np.nextafter(float(saved[audit_prefix + field][0]), np.inf)], dtype=np.float64
                    )
                    with pytest.raises(driver.module.VolumeError):
                        typ(*params[:-1], tampered)
                if step == 1:
                    for key, mutate in (
                        (eth_prefix + 'factor.value.second_order', lambda v: v ^ 1),
                        (eth_prefix + 'factor_valid', lambda v: v ^ 1),
                        (eth_prefix + 'factor.value.inputs.1', lambda v: v * 1.4),
                        (eth_prefix + 'sides.0.transport.0', lambda v: v * 1.2),
                    ):
                        tampered = dict(saved)
                        tampered[key] = mutate(saved[key].copy())
                        with pytest.raises(driver.module.VolumeError):
                            typ(*params[:-1], tampered)
            raise _SnapshotsChecked

        driver.run_type = inspect_and_check

    monkeypatch.setattr(stage.StageDriver, '__init__', install)
    ctrl = RunControl(cpu_threads=16, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    with pytest.raises(_SnapshotsChecked):
        run_case(case, ctrl)
    assert len(verified) == 6


def test_hdf5_inplace_factor_order_tamper_rejected(monkeypatch, tmp_path):
    """P5S-R2: in-place HDF5 edit of factor.second_order must be rejected; restoring it resumes identically."""
    from contextlib import closing
    import h5py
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
            saved = None
            with closing(typ(*params)) as direct:
                outer, inner = -1, 0
                while direct.phase not in (3, 4, 5):
                    before = direct.phase
                    after = direct.advance()
                    if before == 1 and after == 8:
                        outer, inner = outer + 1, 0
                    if before == 8:
                        inner += 1
                    if (outer, inner, after) == (0, 1, 8):
                        saved = direct.snapshot()
                reference.append(direct.take_result(False))
            assert saved is not None
            case = prepared[0]
            path = tmp_path / 'tamper.h5'
            save_solver_checkpoint(SolverCheckpoint(
                str(tmp_path / 'case.h5'), case.case_id, case.model_refs, saved, 'full_3d_continuation_v1'
            ), path)
            target_key = 'state.thermal.value.enthalpy.value.factor.value.second_order'
            orig_val = int(saved[target_key][0])
            with h5py.File(path, 'r+') as f:
                desc = json.loads(f['descriptor'].asstr()[()])
                mutated_path = desc['mapping']['native_state']['mapping'][target_key]['array']
                f[mutated_path][0] = orig_val ^ 1
            with pytest.raises(driver.module.VolumeError):
                typ(*params[:-1], stage.stage_capture.state_dict(load_solver_checkpoint(path).native_state))
            with h5py.File(path, 'r+') as f:
                f[mutated_path][0] = orig_val
            return typ(*params[:-1], stage.stage_capture.state_dict(load_solver_checkpoint(path).native_state))

        driver.run_type = replay

    def compare(raw, *args, **kwargs):
        _compare_capture(reference[0], raw)
        return original(raw, *args, **kwargs)

    run = stage.run_stage

    def remember(driver, case, *args, **kwargs):
        prepared.append(case)
        return run(driver, case, *args, **kwargs)

    monkeypatch.setattr(stage, 'run_stage', remember)
    monkeypatch.setattr(stage.StageDriver, '__init__', install)
    monkeypatch.setattr(stage, 'copy_result', compare)
    ctrl = RunControl(cpu_threads=16, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    compute(heos_case(3, 2, (32, 32, 16)), control=ctrl)
    assert len(reference) == 1


def test_local_pressure_sco2_9col_continuity_and_threads(monkeypatch):
    """P5S-R3: local-pressure sCO2 keeps 513x9 transport table with smooth dP across 2% pressure span."""
    from tm1.data_types.compute_config import (
        ComputeConfig,
        ExtrapPolicy,
        FluidConfig,
        GeometryConfig,
        PartialBCConfig,
        SolverConfig,
    )
    from tm1.postprocess.api import evaluate
    from tm1.preprocess.api import prepare_case
    from tm1.solvers.api import run_case

    monkeypatch.setenv('TPMSHX_SCO2_COMPRESSIBLE', '1')

    def run_point(u_a: float, threads: int):
        cc = ComputeConfig(
            geometry=GeometryConfig(
                tpms='Gyroid', L_dom_m=0.182, H_dom_m=0.042, Lz_m=0.042,
                L_cell_mm=7.0, t_wall_mm=0.5, k_s_W_mK=16.0,
            ),
            fluid_A=FluidConfig(type='sco2', u_mps=u_a, T_in_K=309.5, P_in_Pa=8.07e6),
            fluid_B=FluidConfig(type='water', u_mps=0.3, T_in_K=298.0, P_in_Pa=0.2e6),
            bc_A=PartialBCConfig(dir=0, in_ctr=0.021, in_w=0.042, out_ctr=0.021, out_w=0.042),
            bc_B=PartialBCConfig(dir=3, in_ctr=0.146, in_w=0.042, out_ctr=0.036, out_w=0.042),
            solver=SolverConfig(Nx=32, Ny=16, Nz=16),
            extrap=ExtrapPolicy(allow=True),
        )
        case = prepare_case(cc, case_id=f'p5r3_{u_a}_{threads}')
        ctrl = RunControl(cpu_threads=threads, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
        res = run_case(case, ctrl)
        perf = evaluate(res)
        assert res.run_status['converged']
        assert perf.qualification['physical']['status'] == 'passed'
        return float(perf.metrics['dP_A'].value), float(perf.metrics['Q'].value)

    dp_18, q_18 = run_point(1.8, 16)
    dp_351, q_351 = run_point(3.51, 16)
    dp_3511, _ = run_point(3.511, 16)
    dp_352, q_352 = run_point(3.52, 16)
    # Without the 3-column jump at 2% span, dP_A increases smoothly (~95 Pa per 0.001 m/s).
    step_001 = dp_3511 - dp_351
    step_009 = dp_352 - dp_3511
    assert 60.0 < step_001 < 140.0, (dp_351, dp_3511, dp_352)
    assert abs(step_001 / 0.001 - step_009 / 0.009) / (step_009 / 0.009) < 0.05
    assert dp_18 < dp_351 < dp_352 and q_18 < q_351 < q_352

    # Verify 1/8/16 thread consistency at u=3.3 m/s (<2% pressure span) and off/on toggle.
    dp_1, q_1 = run_point(3.3, 1)
    dp_8, q_8 = run_point(3.3, 8)
    dp_16, q_16 = run_point(3.3, 16)
    assert abs(dp_8 - dp_16) < 1e-3 and abs(q_8 - q_16) < 1e-4
    # 513x9 table matches 1-thread exact HEOS closely (well below 0.05% vs 0.185% 3-col error).
    assert abs(dp_16 - dp_1) / dp_1 < 5e-4 and abs(q_16 - q_1) / q_1 < 5e-4
    monkeypatch.setenv('TPMSHX_SCO2_COMPRESSIBLE', '0')
    dp_off, q_off = run_point(3.3, 16)
    assert abs(dp_16 - dp_off) > 1000.0 and q_off > 0.0


@pytest.mark.slow
def test_large_2d_true_enthalpy_co2_n_ge_8192():
    """P5S-R6: real large 2D true-enthalpy sCO2-water solve (n=8192, 3n=24576 >= 16384)."""
    from tests.python.native.full_thermal_reference import assert_selected_enthalpy
    from tm1.data_types.compute_config import (
        ComputeConfig,
        FluidConfig,
        GeometryConfig,
        PartialBCConfig,
        SolverConfig,
    )
    from tm1.postprocess.api import evaluate
    from tm1.preprocess.prepare_2d import prepare_case
    from tm1.solvers.api import run_case

    cc = ComputeConfig(
        geometry=GeometryConfig(
            tpms='Gyroid', L_dom_m=0.182, H_dom_m=0.042,
            L_cell_mm=7.0, t_wall_mm=0.5, k_s_W_mK=16.0,
        ),
        fluid_A=FluidConfig(type='sco2', u_mps=0.5, T_in_K=400.0, P_in_Pa=10.0e6),
        fluid_B=FluidConfig(type='water', u_mps=0.3, T_in_K=300.0, P_in_Pa=0.2e6),
        bc_A=PartialBCConfig(dir=0, in_ctr=0.021, in_w=0.042, out_ctr=0.021, out_w=0.042),
        bc_B=PartialBCConfig(dir=1, in_ctr=0.021, in_w=0.042, out_ctr=0.021, out_w=0.042),
        solver=SolverConfig(Nx=256, Ny=32, Nz=1, max_outer_ltne=8, max_iter_simple=1500),
    )
    case = prepare_case(cc, case_id='p5r6_2d_8192')
    ctrl = RunControl(cpu_threads=8, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    res = run_case(case, ctrl)
    perf = evaluate(res)
    assert res.run_status['converged']
    assert perf.qualification['physical']['status'] == 'passed'
    assert perf.metrics['Q'].value > 0.0
    assert perf.metrics['energy_imbalance_rel'].value < 1e-8
    assert_selected_enthalpy(res)


@pytest.mark.parametrize('shape,ts_init,expect_coarse,run_to_end', [
    pytest.param((31, 16, 16), None, False, True, marks=pytest.mark.slow),
    ((32, 16, 16), None, True, True),
    ((32, 32, 16), None, True, True),
    pytest.param((200, 50, 50), 800.0, True, False, marks=pytest.mark.slow),
])
def test_step1_dual_anchor_self_snapshot_resume(monkeypatch, tmp_path, shape, ts_init, expect_coarse, run_to_end):
    """P5S-R2a: legitimate step-1 dual-anchor (SOU fine + FOU coarse) self-snapshots resume cleanly."""
    from contextlib import closing
    from tm1.data_types.compute_config import (
        ComputeConfig,
        ExtrapPolicy,
        FluidConfig,
        GeometryConfig,
        PartialBCConfig,
        SolverConfig,
    )
    from tm1.data_types.solver_checkpoint import SolverCheckpoint
    from tm1.file_io.solver_checkpoint_io import load_solver_checkpoint, save_solver_checkpoint
    from tm1.preprocess.api import prepare_case
    from tm1.solvers.api import run_case

    class _Step1Verified(Exception):
        pass

    cc = ComputeConfig(
        geometry=GeometryConfig(
            tpms='Gyroid', L_dom_m=0.182, H_dom_m=0.042, Lz_m=0.042,
            L_cell_mm=7.0, t_wall_mm=0.5, k_s_W_mK=16.0,
        ),
        fluid_A=FluidConfig(type='co2', u_mps=0.4, T_in_K=350.0, P_in_Pa=8.0e6),
        fluid_B=FluidConfig(type='air', u_mps=30.0, T_in_K=1250.0, P_in_Pa=0.15e6),
        bc_A=PartialBCConfig(dir=0, in_ctr=0.021, in_w=0.042, out_ctr=0.021, out_w=0.042),
        bc_B=PartialBCConfig(dir=3, in_ctr=0.146, in_w=0.042, out_ctr=0.036, out_w=0.042),
        solver=SolverConfig(Nx=shape[0], Ny=shape[1], Nz=shape[2], T_s_init_K=ts_init),
        extrap=ExtrapPolicy(allow=False),
    )
    case = prepare_case(cc, case_id=f'p5r2a_{shape[0]}x{shape[1]}x{shape[2]}')
    init = stage.StageDriver.__init__

    def install(driver, *args, **kwargs):
        init(driver, *args, **kwargs)
        typ = driver.run_type

        def inspect_and_resume(*params):
            saved = None
            ref_cap = None
            with closing(typ(*params)) as direct:
                outer, inner = -1, 0
                while direct.phase not in (3, 4, 5):
                    before = direct.phase
                    after = direct.advance()
                    if before == 1 and after == 8:
                        outer, inner = outer + 1, 0
                    if before == 8:
                        inner += 1
                    if outer == 0 and inner == 1 and after == 8:
                        saved = direct.snapshot()
                        if not run_to_end:
                            break
                if run_to_end:
                    ref_cap = direct.take_result(False)
                    assert ref_cap['converged']
            assert saved is not None
            eth = 'state.thermal.value.enthalpy.value.'
            assert int(saved[eth + 'result.iterations'][0]) == 1
            assert int(saved[eth + 'factor_valid'][0]) == 1
            assert int(saved[eth + 'factor.value.second_order'][0]) == 1
            assert bool(saved[eth + 'coarse_factor.present'][0]) is expect_coarse
            if expect_coarse:
                assert int(saved[eth + 'coarse_factor.value.second_order'][0]) == 0

            ckpt_path = tmp_path / f'r2a_{shape[0]}.h5'
            save_solver_checkpoint(SolverCheckpoint(
                str(tmp_path / 'case.h5'), case.case_id, case.model_refs, saved, 'full_3d_continuation_v1'
            ), ckpt_path)
            reloaded = stage.stage_capture.state_dict(load_solver_checkpoint(ckpt_path).native_state)

            base_threads = int(params[4])
            target_sequence = tuple(dict.fromkeys((base_threads, 16, 8, 1)))
            for source in (saved, reloaded):
                for target_threads in target_sequence:
                    with closing(typ(*params[:4], target_threads, *params[5:-1], source)) as moved:
                        assert moved.phase == 8
                        if run_to_end:
                            moved.drive()
                            cap = moved.take_result(False)
                            assert cap['converged']
                            if target_threads == base_threads:
                                _compare_capture(ref_cap, cap)
                            else:
                                np.testing.assert_allclose(cap['duty'], ref_cap['duty'], rtol=1e-5, atol=1e-5)
                        else:
                            moved.advance()

            # Tampered snapshots must still be rejected.
            tamper_key = eth + ('coarse_factor.value.inputs.1' if expect_coarse else 'factor.value.inputs.1')
            tampered = dict(saved)
            tampered[tamper_key] = saved[tamper_key] * 1.4
            with pytest.raises(driver.module.VolumeError):
                typ(*params[:-1], tampered)
            raise _Step1Verified

        driver.run_type = inspect_and_resume

    monkeypatch.setattr(stage.StageDriver, '__init__', install)
    ctrl = RunControl(cpu_threads=16, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    with pytest.raises(_Step1Verified):
        run_case(case, ctrl)
