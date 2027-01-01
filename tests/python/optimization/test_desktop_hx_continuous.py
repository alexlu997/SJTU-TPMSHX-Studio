"""Exercise continuous desktop studies with real preparation and thermal results."""

from copy import deepcopy
from pathlib import Path
import json
from types import SimpleNamespace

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


@pytest.mark.parametrize("q_min,excluded", [(140., 1), (1., 0), (None, 0)])
def test_load_design_rebuilds_continuous_front(tmp_path, q_min, excluded):
    config = cfg(layout="")
    folder = tmp_path / "study"
    mass = None
    if q_min is not None:
        mass = dict(solid_density_kg_m3=8000., conditions=dict(
            one=dict(Q_min_W=q_min, dP_A_max_Pa=1e6, dP_B_max_Pa=1e6, T_out_B_min_K=300.)))
    report = run(conditions(config), output_dir=folder, method="sobol", n_init=2, n_iter=0,
                 field_spec=dict(n_ctrl_x=2, n_ctrl_y=2, symmetric_y=False, spline_order=1,
                                 L_bounds=[4., 8.], t_bounds=[.3, .6]),
                 mass_requirements=mass, workers=1, control=control())
    chosen = 1 - excluded
    assert report["pareto_indices"] == [chosen]
    assert all(row["status"] == "completed" for row in report["history"])
    assert load_design(folder, chosen, config.to_dict())["config"]["zones"]["enabled"]
    if mass:
        assert report["history"][excluded]["feasible"] is (q_min == 1.)

    def reject(changed, index, message):
        (folder / "optimization.json").write_text(json.dumps(changed), encoding="utf-8")
        with pytest.raises(ValueError, match=message):
            load_design(folder, index, config.to_dict())

    reject(dict(report, pareto_indices=[excluded]), excluded, "Pareto")
    reject(dict(report, pareto_indices=[bool(chosen)]), chosen, "Pareto")
    reject(report, bool(chosen), "Pareto")
    damaged = deepcopy(report)
    damaged["history"][chosen]["index"] = excluded
    reject(damaged, chosen, "index")
    damaged = deepcopy(report)
    damaged["history"][excluded]["model_y"][0] += 1.
    reject(damaged, chosen, "observations")
    if mass:
        damaged = deepcopy(report)
        damaged["mass_requirements"]["conditions"]["one"]["Q_min_W"] *= 2
        reject(damaged, chosen, "mass_requirements")
        damaged = deepcopy(report)
        damaged["history"][chosen]["feasible"] = False
        reject(damaged, chosen, "feasibility")
        damaged = deepcopy(report)
        damaged["history"][chosen]["constraint_checks"]["one"]["T_out_B_K"] = 299.
        reject(damaged, chosen, "frozen limits")
    if q_min == 140.:
        damaged = deepcopy(report)
        damaged["pareto_indices"] = [excluded]
        row = damaged["history"][excluded]
        check = row["constraint_checks"]["one"]
        row["feasible"] = check["feasible"] = True
        row["objectives"]["heat_shortfall"] = row["model_y"][1] = check["residuals"][0] = 0.
        reject(damaged, excluded, "frozen limits")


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


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_cross_checkout_resume_and_recheck(tmp_path, monkeypatch, newline):
    from tests.python.solver.test_desktop_hx_replay import resource_copy
    from tm1.preprocess import desktop_hx
    from tm1.file_io.result_io import load_result_header
    from tm1.applications.optimization.continuous_check import recompute

    base = cfg(layout="")
    source = tmp_path / "source"
    original = resource_copy(tmp_path, monkeypatch, newline)
    mass = dict(solid_density_kg_m3=8000., conditions=dict(
        one=dict(Q_min_W=140., dP_A_max_Pa=1e6, dP_B_max_Pa=1e6)))
    with monkeypatch.context() as old:
        old.setattr(desktop_hx, "resources_sha256", lambda: original)
        report = run(conditions(base), output_dir=source, method="sobol", n_init=2, n_iter=0,
                     field_spec=dict(n_ctrl_x=2, n_ctrl_y=2, symmetric_y=False, spline_order=1,
                                     L_bounds=[4., 8.], t_bounds=[.3, .6]),
                     mass_requirements=mass, workers=1, control=control())
    resource_copy(tmp_path, monkeypatch, b"\r\n" if newline == b"\n" else b"\n")
    saved = source / "optimization.json"
    i = report["pareto_indices"][0]
    assert report["resources_sha256"] == original
    resumed = resume(saved, output_dir=tmp_path / "resume", control=control(), workers=1)
    assert resumed["status"] == "completed" and resumed["pareto_indices"] == report["pareto_indices"]
    args = dict(design_index=i, fine_grid=[16, 12, 8])
    context = SimpleNamespace(control=control())
    fine = tmp_path / "fine"
    assert recompute(source, fine, args, context)["state"] == "completed"
    assert load_design(fine, i, base.to_dict())["config"]["zones"]["enabled"]
    for path in fine.rglob("results.h5"):
        assert load_result_header(path).metadata["calibration_evidence"]["resources_sha256"] in (
            original, desktop_hx.resources_sha256())
    model = desktop_hx._RESOURCES / "desktop_hx_v1.json"
    model.write_bytes(model.read_bytes().replace(b"0.028", b"0.029"))
    for operation in (lambda: recompute(source, tmp_path / "invalid", args, context),
                      lambda: resume(saved, output_dir=tmp_path / "invalid", control=control(), workers=1)):
        with pytest.raises(ValueError, match="resources"):
            operation()
        assert not (tmp_path / "invalid").exists()


def test_fine_check_keeps_nu_re_extrapolation(tmp_path):
    from tests.python.worker.test_study import optimization
    from tm1.applications.optimization import optimization_job as job
    from tm1.data_types.compute_config import ComputeConfig

    task = optimization(kind="continuous", mode="min_mass")
    task["base"]["config"]["fluid_A"]["u_mps"] = 1.
    mass = task["mass_requirements"]
    mass["conditions"]["current"]["Q_min_W"] = 40.
    mass["allow_nu_re_extrapolation"] = True
    args = job.study_arguments(ComputeConfig.from_dict(task["base"]["config"]), task["conditions"],
                               task["field_spec"], **task["search"], mass_requirements=mass)
    coarse, fine = tmp_path / "coarse", tmp_path / "fine"
    saved = job._study(**args, output_dir=coarse, workers=1, control=control())
    i = saved["pareto_indices"][0]
    assert read(coarse / "optimization-input.json")["mass_requirements"]["allow_nu_re_extrapolation"] is True
    result = job.fine_check(dict(study_dir=coarse, output_dir=fine, design_index=i, fine_grid=[16, 12, 8]),
                            SimpleNamespace(control=control(), cli=False))
    assert result["state"] == "completed"
    checked = read(fine / "optimization.json")["continuous_checks"][str(i)]
    assert read(fine / checked["directory"] / "batch.json")["allow_nu_re_extrapolation"] is True
    for checks in (saved["history"][i]["constraint_checks"], checked["fine_constraint_checks"]):
        acceptance = checks["current"]["acceptance"]
        assert acceptance["passed"] is True and acceptance["nu_re_extrapolated"] is True
        assert acceptance["strict_passed"] is False
    from tm1.applications.optimization.continuous_check import recompute

    frozen = coarse / "optimization-input.json"
    changed = read(frozen)
    changed["mass_requirements"]["allow_nu_re_extrapolation"] = False
    frozen.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ValueError, match="mass requirements"):
        recompute(coarse, tmp_path / "invalid", dict(design_index=i, fine_grid=[16, 12, 8]),
                  SimpleNamespace(control=control()))
    assert not (tmp_path / "invalid").exists()
