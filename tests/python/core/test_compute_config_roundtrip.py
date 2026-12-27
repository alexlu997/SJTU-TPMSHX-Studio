import json
from dataclasses import asdict
import warnings as _warnings

import pytest

from tm1.data_types import compute_config as compute_config_mod
from tm1.data_types.compute_config import ComputeConfig

def test_cfg_json_roundtrip_non_defaults(tmp_path):
    cfg = ComputeConfig()
    cfg.geometry.tpms = 'Diamond'
    cfg.geometry.L_cell_mm = 5.5
    cfg.geometry.Lz_m = 0.084
    cfg.solver.Nx = 22
    cfg.solver.Nz = 7
    cfg.fluid_A.u_mps = 12.5
    cfg.fluid_A.T_in_K = 422.0
    cfg.fluid_B.type = 'water'
    cfg.fluid_B.P_in_Pa = 101973.0
    p = tmp_path / 'cfg.json'
    cfg.to_json(p)
    back = ComputeConfig.from_json(p)
    assert back == cfg
    assert back.is_3d is True

@pytest.mark.parametrize('nz', [1, 4])
def test_solver_defaults_from_public_config(nz):
    s = ComputeConfig.from_dict({'solver': {'Nz': nz}, 'geometry': {'Lz_m': 0.042}}).solver
    assert s.max_iter_simple is None
    assert s.max_outer_ltne is None
    assert s.outer_tol_K == 0.01
    assert not hasattr(s, 'alpha_T')
    assert not hasattr(s, 'rough_mode')

def test_retired_optimizer_config_is_removed(tmp_path):
    assert not hasattr(compute_config_mod, 'OptimizerConfig')
    cfg = ComputeConfig()
    assert not hasattr(cfg, 'optimizer')
    p = tmp_path / 'cfg.json'
    cfg.to_json(p)
    saved = json.loads(p.read_text(encoding='utf-8'))
    assert 'optimizer' not in saved
    assert ComputeConfig.from_json(p) == cfg
    with pytest.raises(ValueError, match="unknown ComputeConfig fields: \\['optimizer'\\]"):
        ComputeConfig.from_dict({'optimizer': {}})

def test_legacy_json_with_retired_keys_loads(tmp_path):
    blob = {
        'fluid_A': {'type': 'air', 'u_mps': 5.0},
        'solver': {'Nx': 12, 'Ny': 10, 'alpha_T': 0.7, 'tol_simple': 1e-5},
    }
    p = tmp_path / 'legacy.json'
    p.write_text(json.dumps(blob), encoding='utf-8')
    with _warnings.catch_warnings(record=True) as caught:
        _warnings.simplefilter('always')
        cfg = ComputeConfig.from_json(p)
    assert cfg.solver.Nx == 12
    assert any('retired' in str(w.message) for w in caught)
    assert any("budgets use 'solver'" in str(w.message) for w in caught)
    assert 'tol_simple' not in asdict(cfg)['solver']
    with pytest.raises(ValueError, match='rough_mode'):
        ComputeConfig.from_dict({'solver': {'rough_mode': 'norris_1a'}})
