"""Exercise continuous desktop studies with real preparation and thermal results."""

from copy import deepcopy
import csv
from dataclasses import replace
from pathlib import Path
import json
from types import SimpleNamespace

import numpy as np
import pytest

from tests.python.optimization.test_desktop_hx_parametric import conditions
from tests.python.worker.test_desktop_hx_matrix import cfg, control
from tm1.applications.optimization.multi_condition_optimizer import (
    run_multi_condition_optimization as run,
    resume_multi_condition_optimization as resume,
    validate_continuous_search,
)
from tm1.applications.optimization.optimization_job import fine_check, load_design
from tm1.applications.optimization.pareto_io import export_pareto_data
from tm1.file_io.text_file import write_json
from tm1.run_control.cancellation import CancelledError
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


def _two_conditions(folder, q, *, n_init=2, **kwargs):
    config = cfg(layout="")
    rows = conditions(config)
    _, c, a, b = rows[0]
    rows.append(("two", deepcopy(c), a * .99, b * 1.01))
    limits = dict(Q_min_W=1., dP_A_max_Pa=1e6, dP_B_max_Pa=1e6)
    mass = None if q is None else dict(solid_density_kg_m3=8000., conditions=dict(
        one=limits, two=dict(limits, Q_min_W=q, T_out_B_min_K=300.)))
    spec = dict(n_ctrl_x=2, n_ctrl_y=2, symmetric_y=False, spline_order=1,
                L_bounds=[4., 8.], t_bounds=[.3, .6])
    return run(rows, output_dir=folder, method="sobol", n_init=n_init, n_iter=0, field_spec=spec,
               mass_requirements=mass, workers=1, control=control(), **kwargs)


@pytest.mark.parametrize("q,excluded", [(1., 0), (140., 1), (None, 0)])
def test_archive_consumers_verify_all_retained_observations(tmp_path, q, excluded):
    from tm1.applications.optimization.multi_condition_optimizer import _compute_ref_point
    from tests.python.worker.client import HELLO, worker

    folder = tmp_path / "study"
    source = folder / "optimization.json"
    report = _two_conditions(folder, q)
    config = cfg(layout="").to_dict()
    assert report["pareto_indices"] == [1 - excluded]
    assert load_design(folder, 1 - excluded, config)["config"]["zones"]["enabled"]
    fine, table = tmp_path / "fine", tmp_path / "data.csv"

    def reject(doc, match):
        write_json(source, doc)
        with pytest.raises(ValueError, match=match):
            load_design(folder, excluded, config)
        with pytest.raises(ValueError, match=match):
            fine_check(dict(study_dir=folder, output_dir=fine, design_index=excluded, fine_grid=[9, 7, 5]),
                       SimpleNamespace(control=control(), cli=False))
        with pytest.raises(ValueError, match=match):
            export_pareto_data(doc, table, study_dir=folder)
        assert not fine.exists() and not table.exists()

    changed = dict(deepcopy(report), pareto_indices=[excluded])
    reject(changed, "Pareto")
    with pytest.raises(ValueError, match="Pareto"):
        export_pareto_data(changed, table)
    row = changed["history"][excluded]
    if q == 1.:
        truncated = dict(changed, history=[row])
        reject(truncated, "n_evaluated")
        truncated.update(n_evaluated=1, n_usable=1, n_feasible=1)
        reject(truncated, "bound")
        reject(dict(truncated, stop_reason=None), "budget")
        hidden = deepcopy(changed)
        hidden["history"][1].update(status="failed", objectives=None, model_y=None)
        reject(hidden, "n_usable")
        hidden.update(n_usable=1, n_feasible=1, stop_reason=None)
        reject(hidden, "condition batch")
        row["objectives"]["core_mass_kg"], row["model_y"][0] = 1e-8, -1e-8
        reject(changed, "lower bound")
        # A plausible mass above the bound must also agree with results.h5.
        changed["pareto_indices"] = [1]
        row["objectives"]["core_mass_kg"], row["model_y"][0] = .1, -.1
        with pytest.raises(ValueError, match="saved batch"):
            export_pareto_data(changed, table, study_dir=folder)
    elif q is None:
        row.update(objectives=dict(heat_gain_percent=100., pressure_ratio=.01), model_y=[100., -.01])
        changed["ref_point"] = _compute_ref_point(np.array([r["model_y"] for r in changed["history"]])).tolist()
        reject(changed, "saved batch")
    else:
        check = row["constraint_checks"]["two"]
        assert check["Q_W"] < q
        row["feasible"] = check["feasible"] = True
        row["objectives"]["heat_shortfall"] = row["model_y"][1] = check["residuals"][0] = 0.
        for synchronize in (False, True):
            if synchronize:
                check["Q_W"] = q
                reject(changed, "n_feasible")
                changed["n_feasible"] = 2
                reject(changed, "lower bound stop")
                changed["stop_reason"] = "mass_lower_bound"
            match = "saved metrics" if synchronize else "frozen limits"
            reject(changed, match)
            for options in (dict(pause_check=lambda: True), dict(control=replace(control(), cancel_check=lambda: True)), {}):
                dest, updates = tmp_path / "resume", []
                with pytest.raises(ValueError, match=match):
                    resume(source, output_dir=dest, workers=1, on_update=updates.append,
                           on_output_created=updates.append, **options)
                assert not updates and not dest.exists()
        with worker(tmp_path / "store") as client:
            client.call("protocol.hello", HELLO)
            request = dict(study_dir=str(folder), design_index=excluded, current_config=config)
            error = client.response(client.send("optimization.load_design", request))["error"]
            assert "saved metrics" in error["message"]
        evidence = folder / "design_0001/condition_002/run/metrics.json"
        metrics = read(evidence)
        assert -metrics["metrics"]["Q_B"]["value"] < q
        write_json(source, report)
        metrics["metrics"]["T_out_B"]["value"] += 1.
        write_json(evidence, metrics)
        with pytest.raises(ValueError, match="saved metrics"):
            load_design(folder, 0, config)


def test_replay_publishes_only_verified_rows_across_interruptions(tmp_path):
    folder = tmp_path / "study"
    report = _two_conditions(folder, 140.)
    source = folder / "optimization.json"
    assert report["pareto_indices"] == [0] and report["n_feasible"] == 1
    write_json(source, dict(report, pareto_indices=[1]))
    for stop in ("pause", "cancel", "during"):
        out, updates = tmp_path / stop, []

        def pause():
            return stop == "pause" or (stop == "during" and updates[-1]["report"]["stage"] == "initial"
                                       and any(c["stage"] == "qualification" for c in updates[-1]["conditions"]))

        with pytest.raises(CancelledError if stop == "cancel" else PausedRun):
            resume(source, output_dir=out, workers=1, on_update=updates.append, pause_check=pause,
                   control=replace(control(), cancel_check=lambda: stop == "cancel"))
        saved = read(out / "optimization.json")
        assert saved["status"] == ("cancelled" if stop == "cancel" else "paused")
        assert updates and all(e["report"]["pareto_indices"] == [0] and e["report"]["n_feasible"] == 1 for e in updates)
        table = out / "front.csv"
        assert export_pareto_data(saved, table, study_dir=out) == dict(n_usable=2, n_pareto=1)
        with table.open(encoding="utf-8-sig", newline="") as stream:
            assert [(r["is_pareto"], r["feasible"]) for r in csv.DictReader(stream)] == [
                ("True", "True"), ("False", "False")]
    replayed = resume(out / "optimization.json", output_dir=tmp_path / "replay", workers=1, control=control())
    assert replayed["status"] == "completed" and replayed["history"] == report["history"]
    assert replayed["pareto_indices"] == [0] and replayed["n_feasible"] == 1


def test_valid_paused_prefix_and_real_lower_bound_stop(tmp_path):
    source, dest = tmp_path / "source", tmp_path / "resume"
    updates = []
    with pytest.raises(PausedRun):
        _two_conditions(source, 1., n_init=4, on_update=updates.append, pause_check=lambda: updates[-1]["report"]["n_usable"] == 1)
    assert load_design(source, 0, cfg(layout="").to_dict())["config"]["zones"]["enabled"]
    complete = resume(source / "optimization.json", output_dir=dest, workers=1, control=control())
    assert complete["stop_reason"] == "mass_lower_bound" and complete["pareto_indices"] == [1]
    assert complete["n_evaluated"] == 2 < complete["design_budget"]
    assert load_design(dest, 1, cfg(layout="").to_dict())["config"]["zones"]["enabled"]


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
