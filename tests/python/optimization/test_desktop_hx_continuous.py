"""Exercise continuous desktop studies with real preparation and thermal results."""

from copy import deepcopy
from pathlib import Path
import json

import pytest

from tests.python.optimization.test_desktop_hx_parametric import conditions
from tests.python.worker.test_desktop_hx_matrix import cfg, control
from tm1.applications.optimization.multi_condition_optimizer import (
    run_multi_condition_optimization as run,
    resume_multi_condition_optimization as resume,
    validate_continuous_search,
)
from tm1.applications.optimization.optimization_job import load_design
from tm1.run_control.paused_run import PausedRun

LIMITS = dict(kind="spline_gradient_v1", max_grad_L=0.05, max_grad_t=0.005)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


@pytest.mark.parametrize("dimension,layout", [(2, "XY"), (3, "XY"), (3, "XYZ")])
def test_original_controls(dimension, layout, tmp_path):
    config = cfg(dim=dimension, layout=layout)
    first = config.to_dict()["zones"]["config"]["x_decision"]
    folder = tmp_path / "study"
    arguments = dict(output_dir=folder, method="sobol", n_init=2, n_iter=1, workers=1, control=control())
    with pytest.raises(ValueError, match="smoothness_infeasible"):
        run(conditions(config), smoothness=dict(LIMITS, max_grad_L=1e-5), **arguments)
    report = run(conditions(config), **arguments)
    assert report["initial_designs"][0] == first
    assert report["n_usable"] == 3, report["reason"]
    assert "smoothness" not in report and "proposal_policy" not in report
    loaded = load_design(folder, report["pareto_indices"][0], config.to_dict())["config"]
    assert loaded["geometry"]["delta_levelset"] == 0.12
    assert loaded["zones"]["enabled"]
    assert ("n_ctrl_z" in loaded["zones"]["config"]) == (layout == "XYZ")


def exercise_search(tmp_path, method, q):
    config = cfg(layout="")
    spec = dict(n_ctrl_x=2, n_ctrl_y=2, symmetric_y=False, spline_order=1,
                L_bounds=[4., 8.], t_bounds=[0.3, 0.6])
    mass = None
    if method == "qlognei":
        mass = dict(solid_density_kg_m3=8000., conditions=dict(
            one=dict(Q_min_W=1e4, dP_A_max_Pa=1e6, dP_B_max_Pa=1e6)))
    folder = tmp_path / "study"
    pause = False

    def update(event):
        nonlocal pause
        pause = bool(event["report"]["proposals"])

    with pytest.raises(PausedRun):
        run(conditions(config), output_dir=folder, method=method, field_spec=spec, smoothness=LIMITS,
            n_init=3, n_iter=1, q_batch=q, seed=17, mass_requirements=mass,
            control=control(), workers=1, on_update=update, pause_check=lambda: pause)
    source = folder / "optimization.json"
    frozen = read(folder / "optimization-input.json")
    paused = read(source)
    assert paused["status"] == "paused"
    report = resume(source, output_dir=tmp_path / "resume", control=control(), workers=1)
    assert report["proposals"] == paused["proposals"]
    assert report["status"] == "completed" and report["n_usable"] == 3 + q
    assert report["proposal_policy"] == "gradient_feasible_v1"
    validate_continuous_search(frozen, report)
    for field in ("proposal_policy", "smoothness", "proposals", "gradient_sampling"):
        bad = deepcopy(report)
        if field == "proposals":
            bad[field][0]["x_decisions"][0][:4] = [4., 8., 4., 8.]
        else:
            del bad[field]
        with pytest.raises(ValueError):
            validate_continuous_search(frozen, bad)
    if method != "sobol":
        bad = deepcopy(report)
        bad["proposals"][0]["smoothness_checks"][0]["L"]["grad_upper"] += 1
        with pytest.raises(ValueError, match="saved gradient certificate"):
            validate_continuous_search(frozen, bad)
    return report


def test_sobol_restart(tmp_path):
    report = exercise_search(tmp_path, "sobol", 2)
    checks = report["gradient_sampling"]["seeded_checks"]
    assert any(c["L"]["reduction_factor"] < 1 for c in checks)
