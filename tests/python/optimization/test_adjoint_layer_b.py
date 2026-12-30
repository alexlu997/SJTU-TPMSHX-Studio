"""Audit Layer B geometry, pullbacks, fresh 3D solves and the sealed offline handoff."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import sys

import numpy as np
import pytest

from tm1.applications.optimization import phase_bundle
from tm1.applications.optimization.adjoint_design import (
    DOMAIN_M, DesignProblem, Merit, Settings, certify_adjoint_design, compute_config, optimize_design,
)
from tm1.applications.optimization.adjoint_surrogate import (
    HelmholtzFilter, TensorLinear, coarea_audit, geometry_surrogate_v1,
)
from tm1.cpp_interface import _native_df
from tm1.solvers.adjoint import FIELDS, METRICS


def relative(a, b):
    scale = np.maximum(abs(a), abs(b))
    assert np.all(scale > 0)
    return abs(a - b) / scale


@pytest.mark.parametrize("topology,digest,count,dh", [
    ("Gyroid", "e4230933735cd9e0132f03b63bd1a7e9a2a363c3a17be94bee277240498f95c0", 20113, 0.01102232535),
    ("Diamond", "a72153dcef4f63210fbaa9f69e9b23b45e5730a86da890dd51916f5c9f2788c1", 13112, 0.01413821403),
])
def test_frozen_coarea_and_phi128(topology, digest, count, dh):
    report = coarea_audit(topology)
    if sys.platform == "win32":
        assert report["table_sha256"] == digest
    assert report["nonpositive_volume_slopes"] == 0
    assert report["positive_area_slopes"] == count
    assert report["relative_to_phi128"]["D_h"]["max_abs"] == pytest.approx(dh)
    for row in report["relative_to_phi128"].values():
        assert 0 < row["rms"] < row["max_abs"] < 0.016


@pytest.mark.parametrize("topology", ["Gyroid", "Diamond"])
def test_geometry_derivatives_and_side_scales(topology):
    coords = np.array([[4.371, 6.289, 7.335, 7.573], [0.346, 0.452, 0.493, 0.562]])
    base = geometry_surrogate_v1(topology, *coords, fluids=("water", "air"))
    assert set(base.fields) == set(FIELDS) | {"scale_F_A", "scale_F_B", "scale_K_A", "scale_K_B"}
    assert base.fields.keys() == base.derivatives.keys()
    assert np.all(base.derivatives["scale_F_A"] == 0)
    assert np.all(base.derivatives["scale_F_B"][:, 1] != 0)
    assert base.derivatives["scale_F_B"][0, 0] == base.derivatives["scale_F_B"][1, -1] == 0
    for axis in range(2):
        delta = np.zeros_like(coords)
        h = 1e-5
        delta[axis] = h
        offsets = [geometry_surrogate_v1(topology, *(coords + k * delta), fluids=("water", "air"))
                   for k in (-2, -1, 1, 2)]
        for step in offsets:
            np.testing.assert_array_equal(base.branches, step.branches)
        for name, gradient in base.derivatives.items():
            a, b, c, d = [step.fields[name] for step in offsets]
            fd = (8 * (c - b) - (d - a)) / (12 * h)
            active = gradient[axis] != 0
            assert np.all(fd[~active] == 0)
            assert np.all(relative(gradient[axis, active], fd[active]) < 1e-7), name
    # Contract both shared and side-specific gradients, plus a scalar reference.
    rng = np.random.default_rng(52)
    bars = {("d_" + k if k.startswith("scale_") else k): rng.normal(size=v.shape) / v
            for k, v in base.fields.items()}
    dref = rng.normal(size=coords.shape)
    direction = rng.normal(size=coords.shape)
    pulled = base.vjp(bars, partial_reference={"D_ref": 0.7}, reference_derivatives={"D_ref": dref})
    expected = sum(np.sum(bars["d_" + k if k.startswith("scale_") else k] * np.sum(g * direction, axis=0))
                   for k, g in base.derivatives.items()) + 0.7 * np.sum(dref * direction)
    assert abs(np.sum(pulled * direction) - expected) < 1e-13


@pytest.mark.parametrize("topology", ["Gyroid", "Diamond"])
@pytest.mark.parametrize("axis,node", [(0, 5.), (0, 6.), (0, 7.), (1, .4), (1, .5)])
def test_df_knot_one_sided(topology, axis, node):
    xy = np.array([[6.62], [.456]])
    xy[axis] = node
    K, cF = _native_df.fixed(topology, *xy)
    scale = _native_df.resolve_hx_v1(topology, "air", *xy)
    slopes = []
    for side, h in (("left", -1e-5), ("right", 1e-5)):
        base = geometry_surrogate_v1(topology, *xy, side=side)
        assert base.node_distance_mm[axis] == 0
        moved = xy.copy()
        moved[axis] += h
        native = (*_native_df.fixed(topology, *moved), _native_df.resolve_hx_v1(topology, "air", *moved))
        for key, value, other in zip(("K", "cF", "scale_F_A"), (K, cF, scale), native, strict=True):
            np.testing.assert_array_equal(base.fields[key], value)
            np.testing.assert_allclose(base.derivatives[key][axis], (other - value) / h, rtol=1e-7, atol=0)
        slopes.append(base.derivatives["K"][axis])
    assert not np.array_equal(*slopes)
    xy[axis] -= 5e-13
    snap = geometry_surrogate_v1(topology, *xy)
    assert snap.derivatives["K"][axis] == snap.derivatives["cF"][axis] == 0


def test_domain_rejection():
    for coords in ((3.999, 0.45), (7.2, 0.603), (np.nan, 0.4)):
        with pytest.raises(ValueError):
            geometry_surrogate_v1("Gyroid", *coords)
    with pytest.raises(ValueError):
        geometry_surrogate_v1("Diamond", 7.2, .45, delta=.01)
    with pytest.raises(ValueError):
        Settings(t_min=0.49)
    with pytest.raises(ValueError):
        Settings(pressure_factor=(0.99, 1.0))


@pytest.mark.parametrize("radius", [0.0, 0.006, 0.008])
def test_helmholtz_neumann_volume_and_transpose(radius):
    shape = (8, 7, 6)
    f = HelmholtzFilter(shape, DOMAIN_M, radius)
    assert abs(f.mass.sum() / np.prod(DOMAIN_M) - 1) < 1e-13
    assert f.mass[1, 1, 1] == 8 * f.mass[0, 0, 0]
    assert np.max(abs(f.apply(np.ones(shape)) - 1)) < 1e-13
    x, g = np.random.default_rng(418).uniform(-1, 1, (2, *shape))
    y = f.apply(x)
    assert abs(np.sum(f.mass * (x - y))) / f.mass.sum() < 1e-13
    assert abs(np.vdot(f.transpose(g), x) - np.vdot(g, y)) < 1e-13
    if radius:
        assert np.max(abs(f.transpose(g) - f.apply(g))) > 1e-3
        assert y.min() > x.min() and y.max() < x.max()
    for axis in range(3):
        assert np.max(abs(f.apply(np.flip(x, axis)) - np.flip(y, axis))) < 1e-13


def test_tensor_sampling_exact_replay_clip_and_transpose():
    s = Settings()
    rng = np.random.default_rng(907)
    widths = []
    for length, count in zip(DOMAIN_M, s.grid, strict=True):
        axis = rng.uniform(0.7, 1.3, count)
        widths.append(length * axis / axis.sum())
    op = TensorLinear(s.shape, DOMAIN_M, widths)
    controls = np.stack([rng.uniform(*bound, s.shape) for bound in s.bounds])
    cfg = compute_config(s, controls)
    original = phase_bundle.field(cfg.to_dict()).evaluate_volume(*s.grid, *widths)
    for values, bound, expected in zip(controls, s.bounds, original, strict=True):
        actual, mask = op.apply(values, bound)
        np.testing.assert_array_equal(actual, expected)
        assert np.all(mask)
        g = rng.normal(size=s.grid) / np.sqrt(actual.size)
        assert abs(np.vdot(op.transpose(g, mask), values) - np.vdot(g, actual)) < 1e-13
    x = rng.uniform(1., 3., s.shape)
    clipped, mask = op.apply(x, (1.8, 2.2))
    assert mask.any() and not mask.all()
    raw, _ = op.apply(x, (1., 3.))
    np.testing.assert_array_equal(np.clip(raw, 1.8, 2.2), clipped)
    assert abs(np.vdot(op.transpose(g, mask), x) - np.vdot(g, mask * raw)) < 1e-13


def assert_history(history):
    for row in history:
        assert row["feasible"] and max(row["pressure_residuals"]) <= 0
        assert row["diagnostics"]["replay_defect"] <= 1e-10
        assert row["diagnostics"]["linear_residual"] <= 1e-10
        assert row["merit"] == pytest.approx(row["heat_objective"] + sum(row["penalties"].values()))
    for prev, nxt in zip(history[:-1], history[1:], strict=True):
        assert prev["metrics"]["Q_adv_A"] < nxt["metrics"]["Q_adv_A"]
        assert prev["merit"] > nxt["merit"]


def test_real_small_comparison_and_pressure_boundary():
    settings = Settings(shape=(2, 2, 2), grid=(4, 3, 2))
    primary, comparator = [optimize_design(settings, method=name, steps=3) for name in ("L-BFGS-B", "SLSQP")]
    for run in (primary, comparator):
        assert_history(run.history)
        assert len(run.history) >= 3 and run.best.values[0] > run.first.values[0]
        assert run.best.values[0] == max(row["metrics"]["Q_adv_A"] for row in run.history)
    assert primary.best.values[0] == pytest.approx(comparator.best.values[0], rel=.03)
    assert any(row["backtracks"] for row in primary.history)
    problem = DesignProblem(settings)
    first = primary.first
    direction = primary.best.x - first.x
    assert np.all(first.jacobian[1:] @ direction < 0)
    # Check the one-sided merit derivative from the feasible side at both caps.
    h = 1e-5
    other = problem.evaluate(first.x + h * direction, values_only=True)
    assert primary.merit.feasible(other, settings)
    fd = (primary.merit.value(other) - primary.merit.value(first)) / h
    assert relative(primary.merit.gradient(first) @ direction, fd) < 1e-4
    with pytest.raises(ValueError, match="no feasible"):
        certify_adjoint_design(replace(primary, best=first), "unused")


def test_knot_crossing_restarts_on_the_new_patch():
    settings = Settings(shape=(2, 2, 2), grid=(4, 3, 2), initial_mm=(7.251, .401),
                        t_bounds=(.35, .49), t_min=.36)
    run = optimize_design(settings, steps=2)
    assert_history(run.history)
    assert run.history[0]["df_patches"][0]["t_mm"] == (.4, .5)
    assert run.history[1]["df_patches"][0]["t_mm"] == (.3, .4)
    assert run.history[1]["df_crossings"] == np.prod(settings.grid)
    assert run.history[2]["df_crossings"] == 0


@pytest.mark.slow
def test_1024_directions_on_regular_volume(tmp_path):
    problem = DesignProblem()
    assert not problem.case.controls["controlled_benchmark"]
    # Break the uniform flow symmetry before sampling independent dense directions.
    # A shared offset keeps the mean response resolvable in each signed random draw.
    rng = np.random.default_rng(20261231)
    x, y, z = np.mgrid[0:1:8j, 0:1:8j, 0:1:8j]
    design = np.stack((7.25 + .18*x - .07*y + .08*z, .445 + .012*x + .022*y - .016*z))
    design += rng.uniform(-1., 1., design.shape) * np.array([.07, .009])[:, None, None, None]
    centre = (design.ravel() - problem.lo) / problem.span
    assert centre.size == 1024 and np.all((centre > 0) & (centre < 1))
    first = problem.evaluate(centre)
    assert first.geometry.fields["L"].shape == (24, 12, 12)
    assert np.all(np.any(first.jacobian != 0, axis=0))
    assert first.diagnostics["sou"] == 0 and first.diagnostics["linear_residual"] <= 1e-10
    assert max(first.diagnostics["fill_A"], first.diagnostics["fill_B"]) <= 16_000_000
    # Make both pressure penalties active for this derivative test only.
    merit = Merit(first.values[0], first.values[1:] * np.array([.98, .97]), np.zeros(2), 2.)
    assert np.all(merit.constraints(first) > 0) and first.smooth > 0
    directions = (rng.uniform(-1., 1., (5, centre.size)) + .6) / 8
    assert np.linalg.matrix_rank(directions) == 5 and np.all(directions != 0)
    steps = (3e-6, 2e-6)

    def check(direction):
        ad = np.r_[first.jacobian @ direction, merit.gradient(first) @ direction]
        estimates = []
        replay = [first.diagnostics["replay_defect"]]
        for step in steps:
            pair = []
            for sign in (1, -1):
                point = problem.evaluate(centre + sign * step * direction, values_only=True)
                np.testing.assert_array_equal(point.geometry.branches, first.geometry.branches)
                for key in ("branch_fingerprint", "active_fingerprint"):
                    assert point.diagnostics[key] == first.diagnostics[key]
                assert np.all(merit.constraints(point) > 0)
                replay.append(point.diagnostics["replay_defect"])
                pair.append(np.r_[point.values, merit.value(point)])
            estimates.append((pair[0] - pair[1]) / (2 * step))
        gap = relative(*estimates)
        assert np.all(gap < 5e-7), (gap, estimates)
        errors = [relative(ad, fd) for fd in estimates]
        assert np.all(np.array(errors) < 1e-6), (ad, estimates, errors)
        return dict(ad=ad.tolist(), fd=np.array(estimates).tolist(), gap=gap.tolist(),
                    relative=np.array(errors).tolist(), replay_max=max(replay))

    workers = int(os.getenv("TPMSHX_ADJOINT_B_WORKERS", "1"))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(check, directions))
    table = dict(steps=steps, directions=rows, diagnostics=first.diagnostics, node_mm=first.geometry.node_distance_mm)
    (tmp_path / "fd.json").write_text(json.dumps(table, allow_nan=False, indent=2), encoding="utf-8")


@pytest.mark.slow
def test_real_1024_optimization_official_and_route2(tmp_path):
    from tm1.applications.ntop.bridge import verify_sealed_v2_bundle

    root = tmp_path / "research"
    run = optimize_design()
    assert len(run.history) == 4 and run.termination == "step_budget"
    assert_history(run.history)
    assert run.best.controls.shape == (2, 8, 8, 8)
    assert np.ptp(run.best.controls[0]) > .05 and np.ptp(run.best.controls[1]) > .01
    assert run.best.x.size == 1024
    assert all(row["diagnostics"]["sou"] == 0 for row in run.history)
    certify_adjoint_design(run, root, accept_research_warnings=True)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["config"]["zones"]["config"]["x_decision"] == run.best.controls.ravel().tolist()
    np.testing.assert_array_equal(manifest["controls"], run.best.controls)
    base, best = (manifest["official"][key] for key in ("baseline", "candidate"))
    assert base["config"]["solver"] == best["config"]["solver"]
    assert best["config"]["flags"]["desktop_hx_v1"] and base["config"]["flags"]["desktop_hx_v1"]
    assert manifest["improvement_W"] > .01 * base["metrics"]["Q_adv_A"]
    for side in "AB":
        assert best["metrics"]["dP_" + side] < base["metrics"]["dP_" + side]
    for key, entry in (("baseline", base), ("candidate", best)):
        assert set(manifest["surrogate_vs_official"][key]) == set(METRICS[:6])
        assert entry["calibration_evidence"]["overall"]["status"] == "extrapolated"
        assert entry["qualification"]["physical"]["passed"]
        assert min(entry["inlet_mass_kg_s"].values()) > 0
        assert not entry["qualification"]["design"]["eligible"]
        for name, sha in (("metrics.json", "metrics_sha256"), ("results.h5", "result_sha256")):
            assert entry["source_hashes"][sha] == phase_bundle.file_info(root / key / name)["sha256"]
    for qc in (manifest["baseline_qc"], manifest["qc"]):
        assert qc["coverage"] == "full_voxel" and qc["export_allowed"]
        assert qc["sampling"]["required_voxels"] == np.prod(qc["checked_counts"])
        assert qc["wall"]["certified"] and qc["wall"]["clearance_lower_mm"] >= run.settings.t_min
        assert qc["continuous_topology"]["certified"] and len(qc["continuous_topology"]["openings"]) == 4
        assert qc["refinement"]["passed"] and qc["failures"] == qc["unresolved"] == []
    receipt = manifest["bundle_receipt"]
    assert len(receipt["files"]) == 14
    bundle = root / "phase_v2"
    assert {p.name for p in bundle.iterdir()} == set(phase_bundle.V2_NAMES)
    mapped = verify_sealed_v2_bundle(bundle, expected_provenance_sha256=receipt["provenance_sha256"])["mapping"]
    assert mapped["plan_sha256"] == receipt["plan_sha256"]
    assert mapped["source"]["result_id"] == best["result_id"]
    assert mapped["source"]["integrity"] == "result_verified"
    assert mapped["warnings_zh"] == manifest["warnings_zh"]


def test_adjoint_design_resolves_solver_consistently_across_deployments(tmp_path, monkeypatch):
    import subprocess
    import sys
    from tm1.applications.optimization import adjoint_design
    from tm1.cpp_interface import extensions

    loaded_default = extensions.load("solver", os.environ.get("TPMSHX_NATIVE_SOLVER_EXTENSION"))
    geom = extensions.load("geometry")
    prep = extensions.load("preparation")
    res = extensions.load("result")

    probe = (
        "import json, os; from tm1.applications.optimization import adjoint_design; "
        "from tm1.cpp_interface import extensions; "
        "d = adjoint_design._resolve_extensions(); "
        "sw = adjoint_design._software(d); "
        "print(json.dumps({'solver_path': str(d['solver'].path), 'exts': sw['extensions']}))"
    )
    # Deployment 1: normal full checkout with zero solver env overrides.
    env_clean = {k: v for k, v in os.environ.items()
                 if k not in ("TPMSHX_NATIVE_SOLVER_EXTENSION", "TPMSHX_SOLVER_EXTENSION")}
    if (extensions.PUBLISHED_LIBRARY_DIR / "windows-x64" / "_tm1_solver.pyd").is_file():
        p1 = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", probe], env=env_clean,
                            text=True, encoding="utf-8", capture_output=True, check=True)
        out1 = json.loads(p1.stdout)
        assert out1["exts"]["solver"] == loaded_default.sha256

    # Deployment 2: linked worktree with ONLY the 4 documented vars (no TPMSHX_SOLVER_EXTENSION, no local lib dir).
    probe_linked = (
        "import json, pathlib; from tm1.cpp_interface import extensions; "
        f"extensions.PUBLISHED_LIBRARY_DIR = pathlib.Path({str(tmp_path / 'empty-lib')!r}); "
        "from tm1.applications.optimization import adjoint_design; "
        "d = adjoint_design._resolve_extensions(); "
        "sw = adjoint_design._software(d); "
        "print(json.dumps({'solver_path': str(d['solver'].path), 'exts': sw['extensions']}))"
    )
    env_linked = {k: v for k, v in os.environ.items() if not k.startswith("TPMSHX_")}
    env_linked.update({
        "TPMSHX_NATIVE_SOLVER_EXTENSION": str(loaded_default.path),
        "TPMSHX_GEOMETRY_EXTENSION": str(geom.path),
        "TPMSHX_PREPARATION_EXTENSION": str(prep.path),
        "TPMSHX_RESULT_EXTENSION": str(res.path),
    })
    p2 = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", probe_linked], env=env_linked,
                        text=True, encoding="utf-8", capture_output=True, check=True)
    out2 = json.loads(p2.stdout)
    assert out2["exts"] == {
        "solver": loaded_default.sha256,
        "preparation": prep.sha256,
        "geometry": geom.sha256,
        "result": res.sha256,
    }

    # Interrupted manifest write must not leave partial output or staging directories behind.
    import types

    stub_metrics = {k: 100.0 for k in METRICS[:6]}
    stub_best = dict(stub_metrics, Q_adv_A=120.0, dP_A=90.0, dP_B=90.0)
    fake_first = types.SimpleNamespace(
        x=np.zeros(16), controls=np.ones((2, 2, 2, 2)), values=np.array([100.0, 100.0, 100.0]),
        metrics=stub_metrics, max_grad=(0.0, 0.0),
    )
    fake_best = types.SimpleNamespace(
        x=np.ones(16), controls=np.ones((2, 2, 2, 2)), values=np.array([120.0, 90.0, 90.0]),
        metrics=stub_best, max_grad=(0.0, 0.0),
    )
    fake_merit = types.SimpleNamespace(
        Q_ref=100.0, limits=np.array([100.0, 100.0]), multipliers=np.zeros(2), penalty=2.0,
        feasible=lambda pt, s: True,
    )
    fake_opt = types.SimpleNamespace(
        settings=Settings(grid=(6, 4, 4), shape=(2, 2, 2)), method="L-BFGS-B", merit=fake_merit,
        first=fake_first, best=fake_best, history=[], termination="step_budget",
    )

    def fake_official(settings, point, folder, *, solver_path):
        folder.mkdir()
        (folder / "results.h5").write_bytes(b"h5")
        (folder / "metrics.json").write_text("{}", encoding="utf-8")
        return dict(
            config={}, case_id="c", result_id="r", metrics=point.metrics,
            source_hashes=dict(config_sha256="0" * 64, result_sha256="1" * 64, metrics_sha256="2" * 64),
        )

    fake_qc = dict(export_allowed=True, coverage="full_voxel", failures=[], unresolved=[])
    fake_plan = types.SimpleNamespace(
        preview=dict(export_allowed=True, stamp=dict(integrity="result_verified"), qc=fake_qc,
                     warnings_zh=[], warning_sha256=None),
    )

    def fake_write_bundle(plan, bundle, **kw):
        bundle.mkdir()
        (bundle / "provenance.json").write_text("{}", encoding="utf-8")
        return dict(files=[{"name": f"f{i}"} for i in range(14)], provenance_sha256="a" * 64, plan_sha256="b" * 64)

    monkeypatch.setattr(adjoint_design, "_official", fake_official)
    monkeypatch.setattr(adjoint_design, "_quality", lambda cfg, sample: fake_qc)
    monkeypatch.setattr(adjoint_design, "coarea_audit", lambda topo: {})
    monkeypatch.setattr(phase_bundle, "build_standalone_phase_plan", lambda *a, **kw: fake_plan)
    monkeypatch.setattr(phase_bundle, "write_phase_bundle", fake_write_bundle)
    monkeypatch.setattr(phase_bundle, "verify_phase_bundle", lambda *a, **kw: [{}] * 14)
    from tm1.applications.ntop import bridge as ntop_bridge
    monkeypatch.setattr(ntop_bridge, "verify_sealed_v2_bundle", lambda *a, **kw: dict(mapping=dict(plan_sha256="b" * 64)))
    monkeypatch.setattr(adjoint_design, "_write_manifest", lambda path, manifest: (_ for _ in ()).throw(OSError("injected manifest write failure")))

    out_dir = tmp_path / "aborted-run"
    with pytest.raises(OSError, match="injected manifest write failure"):
        certify_adjoint_design(fake_opt, out_dir, accept_research_warnings=True)
    assert not out_dir.exists()
    assert not list(tmp_path.glob(".aborted-run.staging-*"))


def test_certify_reclaims_abandoned_stage_but_preserves_live_and_unmarked(tmp_path):
    from pathlib import Path
    import subprocess
    import sys
    from tm1.applications.optimization import adjoint_design
    from tm1.file_io.output_lock import hold_lock

    target = tmp_path / "final"

    def make_stage(token, target_name="final", *, create_dir=True, create_marker=True, bad_ino=False):
        stage, marker, lock = adjoint_design._stage_paths(target, token)
        if create_dir:
            stage.mkdir()
            (stage / "manifest.json").write_text("partial", encoding="utf-8")
        lock.write_bytes(b"\0")
        if create_marker:
            info = os.lstat(stage) if create_dir else None
            marker.write_text(
                json.dumps(
                    dict(
                        format=adjoint_design._STAGE_FORMAT,
                        target_name=target_name,
                        stage_name=stage.name,
                        stage_dev=int(info.st_dev) if info else 1,
                        stage_ino=(int(info.st_ino) + 1 if bad_ino else int(info.st_ino)) if info else 2,
                        pid=999999,
                    )
                ),
                encoding="utf-8",
            )
        return stage, marker, lock

    abandoned, ab_marker, ab_lock = make_stage("a" * 32)
    live, live_marker, live_lock = make_stage("b" * 32)
    unmarked, _, _ = make_stage("c" * 32, create_marker=False)
    other_target, other_marker, other_lock = make_stage("d" * 32, target_name="other")
    wrong_ino, wi_marker, wi_lock = make_stage("e" * 32, bad_ino=True)
    _, stale_marker, stale_lock = make_stage("f" * 32, create_dir=False)

    # Cross-platform Window B: transient PermissionError on first reclaim preserves marker/lock,
    # and the second reclaim removes stage, marker, and lock cleanly while preserving protected dirs.
    orig_rmtree = adjoint_design.shutil.rmtree
    blocked = {"hit": False}

    def fail_once(path, *a, **kw):
        if Path(path) == abandoned and not blocked["hit"]:
            blocked["hit"] = True
            raise PermissionError("transient read lock")
        return orig_rmtree(path, *a, **kw)

    with hold_lock(live_lock):
        adjoint_design.shutil.rmtree = fail_once
        try:
            adjoint_design._reclaim_abandoned_stages(target)
            assert blocked["hit"] and abandoned.is_dir() and ab_marker.is_file() and ab_lock.is_file()
        finally:
            adjoint_design.shutil.rmtree = orig_rmtree
        adjoint_design._reclaim_abandoned_stages(target)
        assert not abandoned.exists() and not ab_marker.exists() and not ab_lock.exists()
        assert not stale_marker.exists() and not stale_lock.exists()
        assert live.is_dir() and live_marker.is_file()
        assert unmarked.is_dir()
        assert other_target.is_dir() and other_marker.is_file() and other_lock.is_file()
        assert wrong_ino.is_dir() and wi_marker.is_file() and wi_lock.is_file()

    # Cross-platform Window A + retry-with-transient-rmtree-failure + post-rename marker retention & public cleanup.
    run_target = tmp_path / "window_ab" / "final"
    run_target.parent.mkdir(parents=True)
    stub_setup = [
        "import os, pathlib, types, numpy as np",
        "from tm1.applications.optimization import adjoint_design, phase_bundle",
        "from tm1.applications.ntop import bridge as ntop_bridge",
        "m0 = {k: 100.0 for k in adjoint_design.METRICS[:6]}",
        "m1 = dict(m0, Q_adv_A=120.0, dP_A=90.0, dP_B=90.0)",
        "p0 = types.SimpleNamespace(x=np.zeros(16), controls=np.ones((2,2,2,2)), values=np.array([100.,100.,100.]), metrics=m0, max_grad=(0.,0.))",
        "p1 = types.SimpleNamespace(x=np.ones(16), controls=np.ones((2,2,2,2)), values=np.array([120.,90.,90.]), metrics=m1, max_grad=(0.,0.))",
        "merit = types.SimpleNamespace(Q_ref=100., limits=np.array([100.,100.]), multipliers=np.zeros(2), penalty=2., feasible=lambda pt, s: True)",
        "opt = types.SimpleNamespace(settings=adjoint_design.Settings(grid=(6,4,4), shape=(2,2,2)), method='L-BFGS-B', merit=merit, first=p0, best=p1, history=[], termination='step_budget')",
        "def fake_off(s, pt, folder, *, solver_path):",
        "    folder.mkdir(); (folder / 'results.h5').write_bytes(b'h5'); (folder / 'metrics.json').write_text('{}', encoding='utf-8')",
        "    return dict(config={}, case_id='c', result_id='r', metrics=pt.metrics, source_hashes=dict(config_sha256='0'*64, result_sha256='1'*64, metrics_sha256='2'*64))",
        "qc = dict(export_allowed=True, coverage='full_voxel', failures=[], unresolved=[])",
        "plan = types.SimpleNamespace(preview=dict(export_allowed=True, stamp=dict(integrity='result_verified'), qc=qc, warnings_zh=[], warning_sha256=None))",
        "def fake_wb(pl, b, **kw):",
        "    b.mkdir(); (b / 'provenance.json').write_text('{}', encoding='utf-8')",
        "    return dict(files=[{'name': f'f{i}'} for i in range(14)], provenance_sha256='a'*64, plan_sha256='b'*64)",
        "adjoint_design._official = fake_off",
        "adjoint_design._quality = lambda c, s: qc",
        "adjoint_design.coarea_audit = lambda t: {}",
        "phase_bundle.build_standalone_phase_plan = lambda *a, **kw: plan",
        "phase_bundle.write_phase_bundle = fake_wb",
        "phase_bundle.verify_phase_bundle = lambda *a, **kw: [{}] * 14",
        "ntop_bridge.verify_sealed_v2_bundle = lambda *a, **kw: dict(mapping=dict(plan_sha256='b'*64))",
    ]
    kill_before_rename = "\n".join([
        *stub_setup,
        "orig = pathlib.Path.rename",
        "def stop_rename(self, dst):",
        "    if '.final.staging-' in self.name:",
        "        os._exit(93)",
        "    return orig(self, dst)",
        "pathlib.Path.rename = stop_rename",
        f"adjoint_design.certify_adjoint_design(opt, pathlib.Path({str(run_target)!r}), accept_research_warnings=True)",
    ])
    p1 = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", kill_before_rename], text=True, capture_output=True)
    assert p1.returncode == 93, (p1.returncode, p1.stderr)
    assert not run_target.exists()
    leftover_stages = [p for p in run_target.parent.glob(".final.staging-*") if p.is_dir()]
    assert len(leftover_stages) == 1
    old_stage = leftover_stages[0]
    assert (run_target.parent / f"{old_stage.name}.json").is_file()
    assert (run_target.parent / f"{old_stage.name}.lock").is_file()

    # Cross-platform retry: first rmtree on old_stage fails once with PermissionError (retaining marker/lock),
    # then pre-rename reclaim cleans old_stage; post-rename marker unlink fails once without failing delivery.
    retry_code = "\n".join([
        *stub_setup,
        "orig_rt = adjoint_design.shutil.rmtree",
        "blocked = {'rt': False}",
        f"old = pathlib.Path({str(old_stage)!r})",
        "def fail_old_once(p, *a, **kw):",
        "    if pathlib.Path(p) == old and not blocked['rt']:",
        "        blocked['rt'] = True",
        "        raise PermissionError('transient')",
        "    return orig_rt(p, *a, **kw)",
        "adjoint_design.shutil.rmtree = fail_old_once",
        "orig_unlink = pathlib.Path.unlink",
        "def fail_new_marker(self, missing_ok=False):",
        "    if self.name.startswith('.final.staging-') and self.name.endswith('.json') and self.name != old.name + '.json':",
        "        raise PermissionError('marker busy after rename')",
        "    return orig_unlink(self, missing_ok=missing_ok)",
        "pathlib.Path.unlink = fail_new_marker",
        f"m = adjoint_design.certify_adjoint_design(opt, pathlib.Path({str(run_target)!r}), accept_research_warnings=True)",
        "assert blocked['rt'] and m['improvement_W'] == 20.0",
    ])
    p2 = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", retry_code], text=True, capture_output=True)
    assert p2.returncode == 0, (p2.returncode, p2.stdout, p2.stderr)
    assert not old_stage.exists()
    assert (run_target / "manifest.json").is_file()
    manifest_bytes = (run_target / "manifest.json").read_bytes()
    assert {p.name for p in run_target.iterdir()} == {"baseline", "candidate", "manifest.json", "phase_v2"}
    # Post-rename busy marker/lock survived without falsely failing delivery, and public CLI sweeps them
    # while still refusing to overwrite the committed target.
    rem_markers = list(run_target.parent.glob(".final.staging-*.json"))
    assert len(rem_markers) == 1
    p_cli = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "tm1.applications.optimization.adjoint_design",
         "--output", str(run_target), "--steps", "1"],
        text=True, capture_output=True,
    )
    assert p_cli.returncode == 2
    assert (run_target / "manifest.json").read_bytes() == manifest_bytes
    assert list(run_target.parent.glob(".final.staging-*")) == []


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_certify_reclaim_retains_marker_under_windows_read_handle(tmp_path):
    import subprocess
    import sys
    import time
    from tm1.applications.optimization import adjoint_design

    run_target = tmp_path / "win_handle" / "final"
    run_target.parent.mkdir(parents=True)
    old_stage, old_marker, old_lock = adjoint_design._stage_paths(run_target, "a" * 32)
    old_stage.mkdir()
    (old_stage / "manifest.json").write_text("partial", encoding="utf-8")
    old_lock.write_bytes(b"\0")
    info = os.lstat(old_stage)
    old_marker.write_text(
        json.dumps(dict(
            format=adjoint_design._STAGE_FORMAT, target_name="final", stage_name=old_stage.name,
            stage_dev=int(info.st_dev), stage_ino=int(info.st_ino), pid=999999,
        )),
        encoding="utf-8",
    )

    with (old_stage / "manifest.json").open("rb"):
        adjoint_design._reclaim_abandoned_stages(run_target)
        assert old_stage.is_dir() and old_marker.is_file() and old_lock.is_file()

    gate = run_target.parent / "release.go"
    retry_code = "\n".join([
        "import os, pathlib, time, types, numpy as np",
        "from tm1.applications.optimization import adjoint_design, phase_bundle",
        "from tm1.applications.ntop import bridge as ntop_bridge",
        "m0 = {k: 100.0 for k in adjoint_design.METRICS[:6]}",
        "m1 = dict(m0, Q_adv_A=120.0, dP_A=90.0, dP_B=90.0)",
        "p0 = types.SimpleNamespace(x=np.zeros(16), controls=np.ones((2,2,2,2)), values=np.array([100.,100.,100.]), metrics=m0, max_grad=(0.,0.))",
        "p1 = types.SimpleNamespace(x=np.ones(16), controls=np.ones((2,2,2,2)), values=np.array([120.,90.,90.]), metrics=m1, max_grad=(0.,0.))",
        "merit = types.SimpleNamespace(Q_ref=100., limits=np.array([100.,100.]), multipliers=np.zeros(2), penalty=2., feasible=lambda pt, s: True)",
        "opt = types.SimpleNamespace(settings=adjoint_design.Settings(grid=(6,4,4), shape=(2,2,2)), method='L-BFGS-B', merit=merit, first=p0, best=p1, history=[], termination='step_budget')",
        "def fake_off(s, pt, folder, *, solver_path):",
        "    folder.mkdir(); (folder / 'results.h5').write_bytes(b'h5'); (folder / 'metrics.json').write_text('{}', encoding='utf-8')",
        "    return dict(config={}, case_id='c', result_id='r', metrics=pt.metrics, source_hashes=dict(config_sha256='0'*64, result_sha256='1'*64, metrics_sha256='2'*64))",
        "qc = dict(export_allowed=True, coverage='full_voxel', failures=[], unresolved=[])",
        "plan = types.SimpleNamespace(preview=dict(export_allowed=True, stamp=dict(integrity='result_verified'), qc=qc, warnings_zh=[], warning_sha256=None))",
        "def fake_wb(pl, b, **kw):",
        "    b.mkdir(); (b / 'provenance.json').write_text('{}', encoding='utf-8')",
        "    return dict(files=[{'name': f'f{i}'} for i in range(14)], provenance_sha256='a'*64, plan_sha256='b'*64)",
        "adjoint_design._official = fake_off",
        "adjoint_design._quality = lambda c, s: qc",
        "adjoint_design.coarea_audit = lambda t: {}",
        "phase_bundle.build_standalone_phase_plan = lambda *a, **kw: plan",
        "phase_bundle.write_phase_bundle = fake_wb",
        "phase_bundle.verify_phase_bundle = lambda *a, **kw: [{}] * 14",
        "ntop_bridge.verify_sealed_v2_bundle = lambda *a, **kw: dict(mapping=dict(plan_sha256='b'*64))",
        "orig_wm = adjoint_design._write_manifest",
        "def wait_release(path, manifest):",
        "    orig_wm(path, manifest)",
        f"    g = pathlib.Path({str(gate)!r})",
        "    deadline = time.monotonic() + 15.0",
        "    while not g.exists() and time.monotonic() < deadline:",
        "        time.sleep(0.02)",
        "adjoint_design._write_manifest = wait_release",
        f"adjoint_design.certify_adjoint_design(opt, pathlib.Path({str(run_target)!r}), accept_research_warnings=True)",
    ])
    proc = None
    try:
        with (old_stage / "manifest.json").open("rb") as held:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-X", "utf8", "-c", retry_code],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            deadline = time.monotonic() + 15.0
            markers = []
            while time.monotonic() < deadline:
                markers = [p for p in run_target.parent.glob(".final.staging-*.json") if p.name != old_marker.name]
                if markers:
                    break
                time.sleep(0.02)
            assert markers, "retry stage marker did not appear"
            assert old_marker.is_file() and old_lock.is_file(), "old marker must survive blocked reclaim"
            held.close()
            gate.write_text("go", encoding="utf-8")
            out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, (proc.returncode, out, err)
    finally:
        gate.write_text("go", encoding="utf-8")
        if proc is not None and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
    assert (run_target / "manifest.json").is_file()
    assert list(run_target.parent.glob(".final.staging-*")) == []
