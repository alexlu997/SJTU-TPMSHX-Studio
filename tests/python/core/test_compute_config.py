from __future__ import annotations

from dataclasses import replace
import json, tempfile
from pathlib import Path
import numpy as np
import pytest

from tm1.data_types.compute_config import (
    ComputeConfig, ExtrapPolicy, FeatureFlags, FluidConfig, GeometryConfig, PartialBCConfig, SolverConfig, ZoneInputConfig,
)

def _from_tmp_json(src: ComputeConfig | dict) -> ComputeConfig:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'cfg.json'
        if isinstance(src, ComputeConfig):
            src.to_json(str(path))
        else:
            path.write_text(json.dumps(src), encoding='utf-8')
        return ComputeConfig.from_json(str(path))

def test_default_compute_config_is_2d():
    cfg = ComputeConfig()
    assert (cfg.solver.Nz, cfg.is_3d, cfg.fluid_A.type, cfg.geometry.tpms) == (1, False, 'air', 'Gyroid')

def test_is_3d_triggers_at_nz_2():
    cfg = ComputeConfig()
    for nz, expected in ((1, False), (2, True), (20, True)):
        cfg.solver.Nz = nz
        assert cfg.is_3d is expected

def test_json_roundtrip_canonical():
    cfg2 = _from_tmp_json(ComputeConfig(
        fluid_A=FluidConfig(type='air', u_mps=12.3, T_in_K=420.0, P_in_Pa=2e5),
        fluid_B=FluidConfig(type='water', u_mps=0.15, T_in_K=305.0, P_in_Pa=1.5e5),
        geometry=GeometryConfig(tpms='Diamond', L_cell_mm=8.0, t_wall_mm=0.5, k_s_W_mK=18.0, L_dom_m=0.20, H_dom_m=0.05, Lz_m=0.05),
        solver=SolverConfig(Nx=40, Ny=80, Nz=10, T_s_init_K=350.0),
    ))
    assert cfg2.fluid_A.u_mps == pytest.approx(12.3) and cfg2.fluid_B.type == 'water' and cfg2.geometry.tpms == 'Diamond'
    assert cfg2.geometry.Lz_m == pytest.approx(0.05) and cfg2.solver.Nz == 10 and cfg2.solver.T_s_init_K == pytest.approx(350.0) and cfg2.is_3d

@pytest.mark.parametrize('key', ['port_wall_refine', 'wall_refine_3d'])
@pytest.mark.parametrize('value', [True, False])
def test_removed_wall_refinement_flags_are_not_ignored(key, value):
    with pytest.raises(ValueError, match=rf'Wall refinement was removed\. Remove .*flags\.{key}'):
        ComputeConfig.from_dict({'flags': {key: value}})

def test_json_legacy_shanghai_baseline_layout():
    cfg = _from_tmp_json({'_meta': {'case_name': 'unit test'},
                          'geometry': {'tpms': 'Gyroid', 'L_cell_mm': 7.0, 't_wall_mm': 0.6, 'k_s_W_mK': 16.0},
                          'domain': {'L_dom_m': 0.182, 'H_dom_m': 0.042, 'Lz_m': 0.042}})
    assert cfg.geometry.tpms == 'Gyroid' and cfg.fluid_A.type == 'air' and cfg.geometry.L_cell_mm == pytest.approx(7.0)
    assert cfg.geometry.L_dom_m == pytest.approx(0.182) and cfg.geometry.Lz_m == pytest.approx(0.042)

def test_repo_shanghai_baseline_loads():
    cfg = ComputeConfig.from_json(Path(__file__).resolve().parents[3] / 'src' / 'tm1' / 'model_configs' / 'shanghai_baseline.json')
    assert cfg.geometry.tpms == 'Gyroid' and cfg.geometry.L_cell_mm == pytest.approx(7.0) and cfg.geometry.L_dom_m == pytest.approx(0.182)

def test_c4_new_dataclasses_have_safe_defaults():
    bc, zn, fl, ex = PartialBCConfig(), ZoneInputConfig(), FeatureFlags(), ExtrapPolicy()
    assert (bc.dir, bc.in_w, bc.in_ctr, bc.in_z_ctr, bc.out_z_w) == (0, 0.0, 0.0, None, None)
    assert (zn.enabled, zn.axis, zn.grid, zn.pareto_x_decision) == (False, 'y', None, None)
    assert (fl.fixed_port_x_cells, fl.variable_rho_cp, fl.temp_unit, ex.allow) == (None, True, 'K', False)

def test_c4_compute_config_default_has_new_fields():
    cfg = ComputeConfig()
    assert all(isinstance(getattr(cfg, a), c) for a, c in (
        ('bc_A', PartialBCConfig), ('bc_B', PartialBCConfig), ('zones', ZoneInputConfig), ('flags', FeatureFlags), ('extrap', ExtrapPolicy)))

def test_c4_json_roundtrip_includes_new_fields():
    cfg2 = _from_tmp_json(ComputeConfig(
        bc_A=PartialBCConfig(dir=0, in_ctr=0.021, in_w=0.02, out_ctr=0.021, out_w=0.02),
        bc_B=PartialBCConfig(dir=3, in_ctr=0.091, in_w=0.08, out_ctr=0.091, out_w=0.08, uniform_inlet_2d=True),
        zones=ZoneInputConfig(enabled=True, axis='x', pareto_y_trans_inlet=0.18),
        flags=FeatureFlags(temp_unit='C'), extrap=ExtrapPolicy(allow=True),
    ))
    assert (cfg2.bc_A.dir, cfg2.bc_B.dir, cfg2.bc_B.uniform_inlet_2d) == (0, 3, True)
    assert cfg2.bc_A.in_ctr == pytest.approx(0.021) and cfg2.zones.pareto_y_trans_inlet == pytest.approx(0.18)
    assert (cfg2.zones.enabled, cfg2.zones.axis, cfg2.flags.temp_unit, cfg2.extrap.allow) == (True, 'x', 'C', True)

def test_uniform_inlet_rejects_text_boolean():
    with pytest.raises(ValueError, match='uniform_inlet_2d must be boolean'): ComputeConfig(bc_B=PartialBCConfig(uniform_inlet_2d='false')).validate()

def test_c4_legacy_json_without_new_fields_keeps_defaults():
    cfg = _from_tmp_json({'fluid_A': {'type': 'air', 'u_mps': 5.0}, 'geometry': {'tpms': 'Gyroid', 'L_dom_m': 0.182}, 'solver': {'Nx': 30}})
    assert (cfg.bc_A.dir, cfg.zones.enabled, cfg.flags.temp_unit, cfg.extrap.allow) == (0, False, 'K', False)

def _small_2d_cfg(**solver_kw):
    return ComputeConfig(
        fluid_A=FluidConfig(type='air', u_mps=5.0, T_in_K=400.0), fluid_B=FluidConfig(type='air', u_mps=10.0, T_in_K=310.0),
        geometry=GeometryConfig(tpms='Gyroid', L_cell_mm=7.0, t_wall_mm=0.6, k_s_W_mK=16.0, L_dom_m=0.06, H_dom_m=0.03),
        solver=SolverConfig(Nx=8, Ny=8, **solver_kw), extrap=ExtrapPolicy(allow=True), flags=FeatureFlags(),
    )

@pytest.mark.slow
def test_2d_max_outer_knob_turns():
    from tm1.applications.result_adapter import compute_result
    Ta_def, Ta_capped, Ta_capped2 = (compute_result(_small_2d_cfg(**kw)).fields['Ta'] for kw in ({}, {'max_outer_ltne': 2}, {'max_outer_ltne': 2}))
    assert np.array_equal(Ta_capped, Ta_capped2), "determinism control failed — cannot attribute differences to the knob"
    assert not np.array_equal(Ta_def, Ta_capped), "max_outer_ltne=2 produced a bit-identical field to the default run — the knob is decorative again"

@pytest.mark.slow
def test_3d_knobs_turn():
    from tests.python.support.cases_3d import air_air_config
    from tm1.preprocess.api import prepare_case
    from tm1.solvers.api import run_case
    base = air_air_config()
    base.solver = replace(base.solver, Nx=8, Ny=6, Nz=6)
    r_def = run_case(prepare_case(base, case_id='outer-default')).metadata['diagnostics']
    base.solver.max_outer_ltne = 2
    r_knob = run_case(prepare_case(base, case_id='outer-cap')).metadata['diagnostics']
    assert len(r_knob['convergence_detail']['outer_dT']) == 2 and len(r_def['convergence_detail']['outer_dT']) > 2
