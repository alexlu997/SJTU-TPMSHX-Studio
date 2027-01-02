"""Audit Layer B geometry, pullbacks, fresh 3D solves and the sealed offline handoff."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import sys

import numpy as np
import pytest

from tm1.applications.optimization import adjoint_design, field_smoothness, phase_bundle
from tm1.applications.optimization.adjoint_design import (
    DOMAIN_M, DesignCancel, DesignProblem, Merit, Settings, adjoint_certification, certify_adjoint_design,
    compute_config, official_recompute, optimize_design,
)
from tm1.applications.optimization.adjoint_surrogate import (
    HelmholtzFilter, TensorLinear, coarea_audit, geometry_surrogate_v1,
)
from tm1.cpp_interface import _native_df
from tm1.data_types.compute_config import FluidConfig, PartialBCConfig, ZoneInputConfig
from tm1.preprocess.api import prepare_inlet_mass_capacities
from tm1.run_control.cancellation import CancelledError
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


@pytest.mark.parametrize("topology", ["Gyroid", "Diamond"])
@pytest.mark.parametrize("fluids", [("air", "sco2"), ("water", "co2"), ("sco2", "air"), ("co2", "water")])
def test_nonuniform_domain_full_chain_duality(topology, fluids):
    rng = np.random.default_rng(9107)
    domain, shape, grid = (.073, .022, .014), (4, 3, 2), (7, 5, 3)
    widths = [rng.dirichlet(np.ones(n)) * d for n, d in zip(grid, domain, strict=True)]
    sampler = TensorLinear(shape, domain, widths)
    filters = [HelmholtzFilter(shape, domain, r) for r in (.005, .003)]
    controls = [rng.uniform(lo, hi, shape) for lo, hi in ((5.1, 6.9), (.36, .54))]
    sampled = [sampler.apply(f.apply(x), bound)[0] for f, x, bound in
               zip(filters, controls, ((4., 8.), (.3, .6)), strict=True)]
    g = geometry_surrogate_v1(topology, *sampled, fluids=fluids, k_s_W_mK=33.5)
    for label, fluid in zip("AB", fluids, strict=True):
        np.testing.assert_array_equal(g.fields["scale_F_" + label],
                                      _native_df.resolve_hx_v1(topology, fluid, *sampled))
        np.testing.assert_array_equal(g.fields["scale_K_" + label], np.ones(grid))
        assert not g.derivatives["scale_K_" + label].any()
        assert bool(g.derivatives["scale_F_" + label].any()) == (fluid == "air")
    reference = geometry_surrogate_v1(topology, *sampled, k_s=16.75)
    np.testing.assert_allclose(g.fields["k_ss"], 2 * reference.fields["k_ss"], rtol=1e-13)

    def dual(a, b):
        assert abs(a - b) / max(1, abs(a), abs(b)) <= 1e-12

    direction = rng.normal(size=(2, *shape))
    tangent, masks = [], []
    for f, dx in zip(filters, direction, strict=True):
        y, z = f.apply(dx), rng.normal(size=shape)
        dual(np.vdot(y, z), np.vdot(dx, f.transpose(z)))
        # The native sampler requires positive physical bounds. Cancel the common offset.
        plus, minus = (sampler.apply(4. + k * y, (.01, 8.))[0] for k in (1, -1))
        dy = (plus - minus) / 2
        bar, mask = rng.normal(size=grid), rng.random(grid) > .15
        dual(np.vdot(dy * mask, bar), np.vdot(y, sampler.transpose(bar, mask)))
        tangent.append(dy * mask)
        masks.append(mask)
    bars, lhs = {}, 0.
    for key, derivative in g.derivatives.items():
        bar = rng.normal(size=grid) / g.fields[key]
        bars["d_" + key if key.startswith("scale_") else key] = bar
        lhs += np.vdot(bar, np.sum(derivative * tangent, axis=0))
    pulled = g.vjp(bars)
    dual(lhs, np.vdot(pulled, tangent))
    gradient = [f.transpose(sampler.transpose(v, mask)) for f, v, mask in zip(filters, pulled, masks, strict=True)]
    dual(lhs, np.vdot(gradient, direction))


def mass_case():
    settings = Settings(grid=(6, 4, 4), shape=(2, 2, 2), pressure_factor=(1.03, 1.03))
    base = compute_config(settings, np.repeat(settings.initial_mm, 8))
    return settings, replace(
        base, zones=ZoneInputConfig(),
        geometry=replace(base.geometry, L_dom_m=.054, H_dom_m=.026, Lz_m=.024, k_s_W_mK=22.),
        fluid_A=replace(base.fluid_A, mass_flow_kg_s=.004), fluid_B=replace(base.fluid_B, mass_flow_kg_s=.06),
        bc_A=PartialBCConfig(dir=0), bc_B=PartialBCConfig(dir=3),
    )


@pytest.fixture
def resource_counts(monkeypatch):
    """Record both the prepared counts and the counts from the native solve."""
    counts = []
    validate = adjoint_design.study_protocol.validate_adjoint_resources

    def record(spec, grid, flow, total):
        validate(spec, grid, flow, total)
        counts.append((*flow, total))

    monkeypatch.setattr(adjoint_design.study_protocol, "validate_adjoint_resources", record)
    return counts


@pytest.mark.parametrize("fluid", ["sco2", "co2"])
def test_eos_design_preparation(fluid, resource_counts):
    s, base = mass_case()
    cfg = replace(base, fluid_A=FluidConfig(type=fluid, u_mps=.1, T_in_K=335., P_in_Pa=8e6))
    problem = DesignProblem(base_config=cfg, field_spec=s.spec)
    assert resource_counts == [(337, 344, 969)]
    assert problem.case.controls["fixed_mass"] == (False, True)
    _, _, sampled, g = problem._geometry(problem.x0)
    np.testing.assert_array_equal(g.fields["scale_F_A"],
                                  _native_df.resolve_hx_v1(s.topology, fluid, *(v for v, _ in sampled)))
    assert not g.derivatives["scale_F_A"].any()


def test_frozen_domain_fixed_mass_gradient_and_scalar_df():
    s, base = mass_case()
    p = DesignProblem(s, base_config=base)
    assert p.domain_m == (.054, .026, .024) and p.actual_grid == s.grid
    assert p.config.bc_B == base.bc_B and p.case.controls["fixed_mass"] == (True, True)
    assert p.filters[0].mass.sum() == pytest.approx(np.prod(p.domain_m), rel=1e-13)
    base.geometry.k_s_W_mK = 37.
    assert p.config.geometry.k_s_W_mK == 22.
    rng = np.random.default_rng(368)
    x = p.x0 + rng.uniform(-.025, .025, p.x0.size)
    d = rng.uniform(-1, 1, x.size)
    v = p.evaluate(x)
    for h in (1e-4, 3e-5):
        a, b = (p.evaluate(x + k * h * d, values_only=True) for k in (1, -1))
        assert len({pt.diagnostics["active_fingerprint_str"] for pt in (v, a, b)}) == 1
        np.testing.assert_allclose((a.values - b.values) / (2*h), v.jacobian @ d, rtol=1e-5)
        assert (a.smooth - b.smooth) / (2*h) == pytest.approx(v.smooth_gradient @ d, rel=1e-6)
    assert a.diagnostics["u_in_A"] != b.diagnostics["u_in_A"]
    penalty, _ = field_smoothness.slope_penalty(v.controls, DOMAIN_M, s.limits)
    assert v.smooth != pytest.approx(s.smooth_weight * penalty)
    cfd = replace(base, df_mode="cfd_smooth", flags=replace(base.flags, desktop_hx_v1=False))
    smooth = DesignProblem(s, base_config=cfd).evaluate(x)
    for label in "AB":
        assert np.all(smooth.geometry.fields["scale_F_" + label] == 1.)
        assert not smooth.geometry.derivatives["scale_F_" + label].any()


def test_invalid_frozen_design():
    s, base = mass_case()
    with pytest.raises(ValueError, match="delta_levelset"):
        DesignProblem(s, base_config=replace(base, geometry=replace(base.geometry, delta_levelset=.01)))
    for spec in (dict(s.spec, n_ctrl_z=1), dict(s.spec, n_ctrl_y=5), dict(s.spec, symmetric_y=True),
                 dict(s.spec, spline_order=2), dict(s.spec, n_ctrl_z=True), dict(s.spec, t_bounds=[.51, .54])):
        with pytest.raises(ValueError):
            DesignProblem(s, base_config=base, field_spec=spec)


def test_cumulative_callbacks_pause_and_restart(monkeypatch):
    settings, base = mass_case()
    frozen = base.to_dict()
    events, counts, accepted, calls = [], [], [], []
    evaluate = DesignProblem.evaluate

    def counted(self, x, **kwargs):
        assert counts[-1] == len(calls) + 1
        calls.append((x.copy(), kwargs["values_only"]))
        return evaluate(self, x, **kwargs)

    def commit(summary, controls, checkpoint):
        assert "controls_mm" not in summary and "x" not in summary and "result_id" not in summary
        assert summary["control_sha256"] == phase_bundle.digest(controls)
        assert checkpoint["controls_mm"] == controls
        assert summary["evaluation"] == counts[-1] == checkpoint["evaluations"]
        assert all(type(summary[k]) is str for k in ("active_fingerprint", "branch_fingerprint"))
        assert all(f"{k}_{u}" in summary for k, u in adjoint_design._UNITS.items())
        assert set(summary["iterations_by_rhs"]) == set(adjoint_design.OBJECTIVES)
        accepted.append((summary, checkpoint))

    monkeypatch.setattr(DesignProblem, "evaluate", counted)
    options = dict(base_config=base, on_stage=events.append, on_evaluation=counts.append, on_accepted=commit)
    paused = optimize_design(settings, **options, steps=2, max_evaluations=24, pause_check=lambda: len(accepted) == 2)
    assert paused.termination == "paused" and not paused.curvature_reset
    assert len(accepted) == 2 and paused.checkpoint == accepted[-1][1]
    parent = json.dumps(paused.checkpoint, allow_nan=False)
    state = json.loads(parent)
    n = paused.evaluations
    start = len(events)
    resumed = optimize_design(settings, **options, resume_state=state)
    assert json.dumps(state, allow_nan=False) == parent
    assert resumed.termination == "step_budget" and resumed.curvature_reset
    assert resumed.checkpoint["restart_count"] == 1 and resumed.checkpoint["curvature_reset"] is True
    np.testing.assert_array_equal(calls[n][0], paused.best.x)
    assert not calls[n][1] and any(values_only for _, values_only in calls)
    assert events[start]["last_committed_seq"] == 2 and events[start]["evaluations"] == n
    assert [e["seq"] for e in events[start:]] == list(range(1, len(events) - start + 1))
    assert all(a["evaluations"] <= b["evaluations"] for a, b in zip(events, events[1:]))
    assert all(a["elapsed_ms"] <= b["elapsed_ms"] for a, b in zip(events[start:], events[start+1:]))
    assert resumed.checkpoint["solver_policy"]["coarea"]["version"] == "geometry_surrogate_v1"
    assert len(resumed.checkpoint["solver_policy"]["solver_sha256"]) == 64
    assert [(row["seq"], row["step"]) for row, _ in accepted] == [(1, 0), (2, 1), (3, 2)]
    assert all(k in {e["stage"] for e in events} for k in
               ("preparing", "primal", "replay", "adjoint", "line_search", "checkpoint"))
    assert events[-1]["last_committed_seq"] == 3 and events[-1]["curvature_reset"] is True
    assert counts == list(range(1, resumed.evaluations + 1)) and len(calls) == resumed.evaluations <= 24
    assert resumed.checkpoint["used_budget"] == resumed.evaluations
    for key in ("Q_ref", "limits", "multipliers", "penalty", "max_steps", "max_evaluations"):
        assert resumed.checkpoint[key] == state[key]
    assert resumed.first.metrics == paused.first.metrics and resumed.best.metrics != paused.best.metrics
    assert_history(resumed.history)
    assert base.to_dict() == frozen
    with pytest.raises(ValueError, match="checkpoint"):
        optimize_design(settings, **options, resume_state=dict(state, evaluations=0))
    with pytest.raises(ValueError, match="frozen"):
        optimize_design(settings, **options, resume_state=state, cpu_threads=2)

    def drift(self, x, **kwargs):
        point = evaluate(self, x, **kwargs)
        point.diagnostics["active_fingerprint_str"] = "1"
        return point

    monkeypatch.setattr(DesignProblem, "evaluate", drift)
    with pytest.raises(ValueError, match="replay mismatch"):
        optimize_design(settings, base_config=base, resume_state=state)


def test_trial_pause_budget_and_cancel_priority():
    s, base = mass_case()
    counts = []
    paused = optimize_design(s, base_config=base, steps=1, max_evaluations=3, on_evaluation=counts.append,
                             pause_check=lambda: len(counts) == 2)
    assert paused.termination == "paused" and paused.checkpoint["step"] == 0
    assert paused.checkpoint["used_budget"] == 2 and paused.history[0]["evaluation"] == 1
    resumed = optimize_design(s, base_config=base, resume_state=paused.checkpoint, on_evaluation=counts.append)
    assert resumed.termination == "evaluation_budget" and counts == [1, 2, 3]
    assert resumed.candidate_config is None
    token = DesignCancel()

    def pause():
        token.cancel()
        return True

    with pytest.raises(CancelledError):
        optimize_design(s, base_config=base, cancel_token=token, pause_check=pause)
    with pytest.raises(CancelledError):
        optimize_design(s, base_config=base, cancel_token=token.native)


def test_no_feasible_ascent_has_no_official_candidate(tmp_path):
    s, base = mass_case()
    run = optimize_design(replace(s, pressure_factor=(1., 1.)), base_config=base, steps=1)
    assert run.termination == "no_feasible_ascent" and run.candidate_config is None
    result = official_recompute(run.baseline_config, run.candidate_config, tmp_path)
    assert result["termination"] == "no_feasible_ascent"
    assert result["candidate"] is None and result["comparison"]["status"] == "unavailable"
    assert result["certification"]["states"]["handoff"] == "disabled" and not list(tmp_path.iterdir())


def test_official_recompute_independent_archives_and_research_gate(tmp_path, monkeypatch):
    from tm1.file_io.metrics_io import load_metrics
    from tm1.applications.worker.study_protocol import validate

    s, base = mass_case()
    run = optimize_design(s, base_config=base, steps=1)
    stages = []
    root = tmp_path / "official"
    monkeypatch.setattr(adjoint_design, "_quality", lambda *a: pytest.fail("unexpected QC"))
    monkeypatch.setattr(phase_bundle, "write_phase_bundle", lambda *a: pytest.fail("unexpected bundle"))
    result = official_recompute(run.baseline_config, run.candidate_config, root,
                                pressure_factor=s.pressure_factor, smoothness=s.limits,
                                points=(run.first, run.best), progress_cb=stages.append)
    assert {event["stage"] for event in stages} == {"official_baseline", "official_candidate"}
    assert [v["stage"] for v in stages if v["percent"] == 100] == ["official_baseline", "official_candidate"]
    assert {p.name for p in root.iterdir()} == {"baseline", "candidate"}
    comparison = result["comparison"]
    assert comparison["status"] == "improved" and comparison["improvement_W"] > 0
    for i, role in enumerate(("baseline", "candidate")):
        row = result[role]
        assert row["role"] == role and row["source"] == "official" and row["index"] == i
        assert row["source_step"] == i and row["actual_grid"] == list(s.grid)
        assert row["control_sha256"] == run.history[i]["control_sha256"]
        assert row["sampled_sha256"] == run.history[i]["sampled_sha256"]
        assert row["row_sha256"] == phase_bundle.digest({k: v for k, v in row.items() if k != "row_sha256"})
        assert set(row["metrics"]) == set(METRICS[:6])
        assert row["inlet_mass_kg_s"] == pytest.approx(dict(A=.004, B=.06), rel=1e-8)
        assert set(row["smoothness"]) == {"L", "t"}
        assert row["config"]["fluid_A"]["u_mps"] == row["inlet_velocity_m_s"]["A"]
        assert row["config"]["fluid_A"]["mass_flow_kg_s"] == base.fluid_A.mass_flow_kg_s
        assert {f["name"] for f in row["files"]} == {"case.yaml", "case.h5", "results.h5", "metrics.json"}
        for f in row["files"]:
            assert phase_bundle.file_info(root / role / f["name"]) == f
        assert row["result_id"] == load_metrics(root / role / "metrics.json").source_result_id
        assert row["qualification"]["physical"]["passed"] and not row["qualification"]["design"]["eligible"]
        assert row["calibration_evidence"]["overall"]["status"] == "extrapolated"
        assert phase_bundle.verify_result(
            row["config"], phase_bundle.field(row["config"]),
            (root / role, root / role, row["case_id"], row["result_id"]),
        )["converged"]
    assert result["baseline"]["inlet_velocity_m_s"] != result["candidate"]["inlet_velocity_m_s"]
    assert result["baseline"]["result_id"] != result["candidate"]["result_id"]
    cert = result["certification"]
    validate(cert["states"], "AdjointStates", "certification.states")
    assert cert["states"] == dict(recompute="passed", comparison="improved", physical="passed", design="rejected",
                                  qc="not_run", handoff="disabled")
    assert cert["handoff_if_qc_passes"] == "research_only"
    assert cert["watermark"] == "research_unqualified"
    assert "calibration_transfer" in cert["design"]["reasons"]
    for role in ("baseline", "candidate"):
        assert cert["design_by_role"][role] == result[role]["qualification"]["design"]
    checked = adjoint_certification(result["baseline"], result["candidate"], pressure_factor=s.pressure_factor, qc="warn")
    assert checked["states"]["handoff"] == "research_only"
    assert checked["design"]["eligible"] is False
    with pytest.raises(FileExistsError):
        official_recompute(run.baseline_config, run.candidate_config, root)

    # Recompute the report from the saved fields. Detect a changed unit and a changed accepted sample.
    folder = root / "candidate"
    row = result["candidate"]
    metrics = json.loads((folder / "metrics.json").read_text(encoding="utf-8"))
    args = folder, run.candidate_config, row["case_id"], row["result_id"], metrics["result_id"]
    bad = replace(run.best, sampled_mm=(run.best.sampled_mm[0] + .001, run.best.sampled_mm[1]))
    with pytest.raises(RuntimeError, match="sampling"):
        adjoint_design._read_official(*args, bad)
    metrics["metrics"]["dP_A"]["spec"]["unit"] = "kPa"
    (folder / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    with pytest.raises(ValueError, match="dP must use"):
        adjoint_design._read_official(*args, run.best)
    metrics["metrics"]["dP_A"]["spec"]["unit"] = "Pa"
    metrics["metrics"]["dP_A"]["value"] += .1
    (folder / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    with pytest.raises(RuntimeError, match="official metrics"):
        adjoint_design._read_official(*args, run.best)


@pytest.mark.parametrize("outcome,comparison,design,handoff", [
    ("eligible", "improved", "eligible", "ready"),
    ("baseline_rejected", "improved", "rejected", "research_only"),
    ("candidate_rejected", "improved", "rejected", "research_only"),
    ("no_reasons", "improved", "unverified", "disabled"),
    ("physical_failure", "improved", "eligible", "disabled"),
    ("missing_calibration", "improved", "eligible", "disabled"),
    ("unresolved_calibration", "improved", "eligible", "disabled"),
    ("no_gain", "no_gain", "eligible", "disabled"),
    ("pressure", "constraint_failed", "eligible", "disabled"),
])
def test_four_decisions_on_verified_fixture(tmp_path, monkeypatch, outcome, comparison, design, handoff):
    s, base = mass_case()
    base = replace(base, fluid_A=FluidConfig(type="sco2", u_mps=.1, T_in_K=335., P_in_Pa=8e6))
    first = compute_config(s, np.repeat(s.initial_mm, 8), base_config=base)
    last = compute_config(s, np.repeat((7.24, .48), 8), base_config=base)
    roles = []

    def fixture(request, point, folder, *, solver_path):
        roles.append(folder.name)
        candidate = folder.name == "candidate"
        metrics = dict.fromkeys(METRICS[:6], 100.)
        if candidate:
            metrics.update(Q_adv_A=100. if outcome == "no_gain" else 101.,
                           dP_B=104. if outcome == "pressure" else 103.)
        rejected = outcome == folder.name + "_rejected" or (candidate and outcome == "no_reasons")
        physical = dict(passed=not (candidate and outcome == "physical_failure"))
        gate = dict(status="rejected" if rejected else "eligible", eligible=not rejected,
                    reasons=["model_scope", "speed_extrapolation"] if rejected and outcome != "no_reasons" else [])
        status = "extrapolated" if rejected or outcome == "unresolved_calibration" else "measured"
        calibration = dict(overall=dict(status=status, evidence_sha256="a" * 64))
        return dict(metrics=metrics, qualification=dict(physical=physical, design=gate),
                    calibration_evidence={} if outcome == "missing_calibration" else calibration)

    monkeypatch.setattr(adjoint_design, "_official", fixture)
    result = official_recompute(first, last, tmp_path, pressure_factor=s.pressure_factor, source_step=3)
    assert roles == ["baseline", "candidate"]
    assert result["candidate"]["source_step"] == 3 and result["candidate"]["index"] == 1
    assert result["comparison"]["status"] == comparison
    cert = result["certification"]
    assert cert["states"]["design"] == design and cert["handoff_if_qc_passes"] == handoff
    assert cert["states"]["physical"] == ("failed" if outcome == "physical_failure" else "passed")
    if design == "rejected":
        assert cert["design"]["reasons"] == ["model_scope", "speed_extrapolation"]
        assert cert["watermark"] == "research_unqualified"
    for qc in ("not_run", "fail", "unresolved", "pass", "warn"):
        cert = adjoint_certification(result["baseline"], result["candidate"], pressure_factor=s.pressure_factor, qc=qc)
        assert cert["states"]["handoff"] == (handoff if qc in ("pass", "warn") else "disabled")


def test_official_rejects_changed_baseline_and_cancellation(tmp_path):
    s, base = mass_case()
    first = compute_config(s, np.repeat(s.initial_mm, 8), base_config=base)
    for last in (replace(first, fluid_A=replace(first.fluid_A, mass_flow_kg_s=.005)),
                 replace(first, geometry=replace(first.geometry, k_s_W_mK=27.)),
                 replace(first, bc_B=PartialBCConfig(dir=2))):
        with pytest.raises(ValueError, match="frozen baseline"):
            official_recompute(first, last, tmp_path)
    token = DesignCancel()
    with pytest.raises(CancelledError):
        official_recompute(first, first, tmp_path, cancel=token, progress_cb=lambda info: token.cancel())
    assert not list(tmp_path.iterdir())


def test_cancel_while_verifying_keeps_unfinished_role_private(tmp_path, monkeypatch):
    s, base = mass_case()
    first = compute_config(s, np.repeat(s.initial_mm, 8), base_config=base)
    token = DesignCancel()
    read = adjoint_design._read_official

    def interrupt(*args):
        assert not (tmp_path / "baseline").exists()
        row = read(*args)
        token.cancel()
        return row

    monkeypatch.setattr(adjoint_design, "_read_official", interrupt)
    with pytest.raises(CancelledError):
        official_recompute(first, first, tmp_path, cancel=token)
    assert not list(tmp_path.iterdir())


def assert_history(history):
    for row in history:
        assert row["feasible"] and max(row["pressure_residuals"]) <= 0
        assert row["diagnostics"]["replay_defect"] <= 1e-10
        assert row["diagnostics"]["linear_residual"] <= 1e-10
        assert row["merit"] == pytest.approx(row["heat_objective"] + sum(row["penalties"].values()))
    for prev, nxt in zip(history[:-1], history[1:], strict=True):
        assert prev["metrics"]["Q_adv_A"] < nxt["metrics"]["Q_adv_A"]
        assert prev["merit"] > nxt["merit"]


def sco2_case(settings, *, fixed):
    base = compute_config(settings, np.repeat(settings.initial_mm, np.prod(settings.shape)))
    base = replace(base, solver=replace(base.solver, max_outer_ltne=120),
                   fluid_A=FluidConfig(type="sco2", u_mps=.3, T_in_K=310., P_in_Pa=8e6),
                   fluid_B=FluidConfig(type="sco2", u_mps=.3, T_in_K=305., P_in_Pa=8e6))
    if not fixed:
        return base
    capacity = prepare_inlet_mass_capacities(base)
    return replace(base, fluid_A=replace(base.fluid_A, mass_flow_kg_s=base.fluid_A.u_mps * capacity["A"]),
                   fluid_B=replace(base.fluid_B, mass_flow_kg_s=base.fluid_B.u_mps * capacity["B"]))


def test_sco2_54_control_direction_and_step(resource_counts):
    settings = Settings(grid=(6, 4, 3), shape=(3, 3, 3))
    base = sco2_case(settings, fixed=False)
    problem = DesignProblem(settings, base_config=base)
    assert resource_counts == [(247, 253, 716)]
    rng = np.random.default_rng(4519)
    x = problem.x0 + rng.uniform(-.025, .025, 54)
    direction = rng.uniform(-1, 1, 54)
    center = problem.evaluate(x)
    assert resource_counts == [(247, 253, 716)] * 2
    assert center.jacobian.shape == (3, 54)
    assert center.diagnostics["variables"] == 716
    assert center.diagnostics["energy_relation_A"] == center.diagnostics["energy_relation_B"] == "eos_h_TP"
    for h in (1e-4, 3e-5):
        plus, minus = (problem.evaluate(x + sign * h * direction, values_only=True) for sign in (1, -1))
        for pt in (plus, minus):
            assert pt.diagnostics["active_fingerprint_str"] == center.diagnostics["active_fingerprint_str"]
            np.testing.assert_array_equal(pt.geometry.branches, center.geometry.branches)
        fd = (plus.values - minus.values) / (2*h)
        assert np.max(relative(fd, center.jacobian @ direction)) <= 1e-4
    run = optimize_design(settings, base_config=base, steps=1)
    assert len(run.history) == 2
    assert_history(run.history)


@pytest.mark.slow
def test_sco2_m3_fixed_mass_official_recompute(tmp_path, resource_counts):
    settings = Settings(grid=(12, 8, 8), shape=(4, 4, 4))
    base = sco2_case(settings, fixed=True)
    target = {"A": base.fluid_A.mass_flow_kg_s, "B": base.fluid_B.mass_flow_kg_s}
    run = optimize_design(settings, base_config=base, steps=3)
    assert len(resource_counts) >= 1 + len(run.history)
    assert set(resource_counts) == {(2881, 2913, 8098)}
    assert run.first.jacobian.shape == run.best.jacobian.shape == (3, 128)
    assert [row["step"] for row in run.history] == [0, 1, 2, 3]
    assert_history(run.history)
    for row in run.history:
        assert row["max_grad_L"] <= settings.max_grad_L and row["max_grad_t"] <= settings.max_grad_t
        diag = row["diagnostics"]
        assert diag["variables"] == 8098 and diag["energy_balance"] <= 1e-8
        for label, mass in target.items():
            assert diag["energy_relation_" + label] == "eos_h_TP"
            assert diag["mass_flow_set_" + label] == pytest.approx(mass, rel=1e-8, abs=0)
            assert diag["mass_in_" + label] == pytest.approx(mass, rel=1e-8, abs=0)
    result = official_recompute(run.baseline_config, run.candidate_config, tmp_path / "official",
                                pressure_factor=settings.pressure_factor, source_step=3,
                                smoothness=settings.limits, points=(run.first, run.best))
    first, last = result["baseline"], result["candidate"]
    assert first["result_id"] != last["result_id"]
    assert result["comparison"]["status"] == "improved"
    assert last["metrics"]["Q_adv_A"] > first["metrics"]["Q_adv_A"]
    assert result["comparison"]["relative"]["Q_adv_A"] >= .002
    for label in "AB":
        assert last["metrics"]["dP_" + label] <= first["metrics"]["dP_" + label]
    cert = result["certification"]
    for role, step in (("baseline", 0), ("candidate", 3)):
        row = result[role]
        assert row["source"] == "official" and row["source_step"] == step
        assert row["actual_grid"] == list(settings.grid)
        assert row["sampled_sha256"] == run.history[step]["sampled_sha256"]
        assert row["inlet_mass_kg_s"] == pytest.approx(target, rel=1e-8, abs=0)
        assert cert["physical"][role] == row["qualification"]["physical"]
        assert cert["design_by_role"][role] == row["qualification"]["design"]
        assert cert["calibration"][role] == row["calibration_evidence"]["overall"]
        assert cert["calibration"][role]["status"] == "extrapolated"
        assert not cert["design_by_role"][role]["eligible"]
    assert cert["states"] == dict(recompute="passed", comparison="improved", physical="passed", design="rejected",
                                  qc="not_run", handoff="disabled")
    assert cert["calibration_verified"] and "calibration_transfer" in cert["design"]["reasons"]
    assert cert["handoff_if_qc_passes"] == "research_only" and cert["watermark"] == "research_unqualified"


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


@pytest.mark.parametrize("grid", [(4, 3, 2), (5, 3, 3), (7, 4, 3)])
def test_strict_df_knot_and_one_sided_directions(grid):
    from tm1.applications.worker.study_protocol import NonsmoothError

    settings, base = mass_case()
    settings = replace(settings, grid=grid, initial_mm=(7., .5), L_bounds=(6., 8.), t_bounds=(.35, .6))
    base = replace(base, solver=replace(base.solver, Nx=grid[0], Ny=grid[1], Nz=grid[2]))
    strict = DesignProblem(settings, base_config=base, branch_policy="reject")
    with pytest.raises(NonsmoothError, match="df_knot") as failure:
        strict.evaluate(strict.x0)
    details = failure.value.details
    assert details["node_distance_mm"] == 0 and details["affected_cells"] == np.prod(grid)
    assert details["jump"] > 0 and details["left_derivative"] != details["right_derivative"]

    problem = DesignProblem(settings, base_config=base, branch_policy="one_sided")
    point = problem.evaluate(problem.x0)
    assert point.diagnostics["df_side"] == "right"
    direction = np.repeat([0., 1.], 8)
    dp = (point.jacobian @ direction)[1:]
    for h in (1.e-4, 3.e-5):
        def difference(delta):
            a, b = [problem.evaluate(problem.x0 + i * delta * direction, values_only=True) for i in (1, 2)]
            assert a.diagnostics["active_fingerprint"] == b.diagnostics["active_fingerprint"] == point.diagnostics["active_fingerprint"]
            return (4 * a.values[1:] - b.values[1:] - 3 * point.values[1:]) / (2 * delta)

        np.testing.assert_allclose(difference(h), dp, rtol=1.e-5)
        np.testing.assert_allclose((difference(-h) - dp) / dp, [.5103, .4685], atol=.005)
    run = optimize_design(settings, base_config=base, branch_policy="one_sided", steps=1)
    assert len(run.history) == 2 and all(row["df_side"] == "right" for row in run.history)
    assert run.history[-1]["df_crossings"] == np.prod(grid)
    smooth = replace(settings, initial_mm=(7.25, .48))
    run = optimize_design(smooth, base_config=base, branch_policy="reject", steps=3)
    assert len(run.history) == 4 and run.termination == "step_budget"
    assert_history(run.history)
    assert all(row["df_side"] is None and row["df_crossings"] == row["snap_changes"] == 0
               for row in run.history)


@pytest.mark.parametrize("L,t", [(7. - 5.e-13, .48), (7.25, .5 - 5.e-13)])
def test_strict_df_snap(L, t):
    from tm1.applications.worker.study_protocol import NonsmoothError

    with pytest.raises(NonsmoothError, match="df_snap") as failure:
        geometry_surrogate_v1("Gyroid", L, t, branch_policy="reject")
    assert failure.value.details["affected_cells"] == 1 and failure.value.details["jump"] > 0


def test_knot_crossing_restarts_on_the_new_patch():
    settings = Settings(shape=(2, 2, 2), grid=(4, 3, 2), initial_mm=(7.251, .401),
                        t_bounds=(.35, .49), t_min=.36)
    run = optimize_design(settings, steps=2)
    assert_history(run.history)
    assert run.history[0]["df_patches"][0]["t_mm"] == (.4, .5)
    assert run.history[1]["df_patches"][0]["t_mm"] == (.3, .4)
    assert run.history[1]["df_crossings"] == np.prod(settings.grid)
    assert run.history[2]["df_crossings"] == 0
    strict = optimize_design(settings, steps=2, branch_policy="reject")
    assert all(row["df_crossings"] == row["snap_changes"] == 0 for row in strict.history)
    assert len(strict.history) == 3 and all(row["backtracks"] for row in strict.history[1:])
    near = replace(settings, initial_mm=(7.251, .4000001))
    stopped = optimize_design(near, steps=2, branch_policy="reject")
    assert stopped.termination == "no_feasible_ascent" and stopped.candidate_config is None
    assert len(stopped.history) == 1 and stopped.evaluations == 1 + 1 + 8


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
def test_real_1024_optimization_official_and_route2(tmp_path, monkeypatch):
    from tm1.applications.ntop.bridge import verify_sealed_v2_bundle

    root = tmp_path / "research"
    run = optimize_design()
    assert len(run.history) == 4 and run.termination == "step_budget"
    assert_history(run.history)
    assert run.best.controls.shape == (2, 8, 8, 8)
    assert np.ptp(run.best.controls[0]) > .05 and np.ptp(run.best.controls[1]) > .01
    assert run.best.x.size == 1024
    assert all(row["diagnostics"]["sou"] == 0 for row in run.history)
    from shutil import copytree
    from tests.python.core.test_ntop_remote import assert_research_bundle_offline

    report = certify_adjoint_design(run, tmp_path / "report", accept_research_warnings=True)
    assert report["certification"]["design"]["eligible"] is False
    assert report["bundle_receipt"] is None and report["bundle_reason"] == "research_ack_required"
    assert not (tmp_path / "report" / "phase_v2").exists()

    def confirm(preview):
        assert preview["watermark"] == "research_unqualified" and preview["disclaimer_zh"]
        assert preview["design"]["reasons"] == report["certification"]["design"]["reasons"]
        return preview["research_acknowledgment_sha256"]

    certify_adjoint_design(run, root, accept_research_warnings=True, research_handoff=True,
                           research_acknowledgment_sha256=confirm)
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
    bundle = copytree(root / "phase_v2", tmp_path / "isolated")
    assert_research_bundle_offline(bundle, tmp_path, monkeypatch)
    for name in ("ntop_mapping.json", "provenance.json"):
        doc = json.loads((bundle / name).read_text(encoding="utf-8"))
        assert doc["source_format"] == "optimization_adjoint_v1" and doc["disclaimer_zh"]
        assert doc["certification"] == manifest["certification"] and doc["watermark"] == "research_unqualified"
        assert doc["design_by_role"] == doc["certification"]["design_by_role"]
        assert doc["design"]["reasons"] and doc["states"]["handoff"] == "research_only"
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
        from hashlib import sha256
        published = extensions.PUBLISHED_LIBRARY_DIR / "windows-x64" / "_tm1_solver.pyd"
        assert out1["exts"]["solver"] == sha256(published.read_bytes()).hexdigest()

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
            qualification=dict(physical=dict(passed=True), design=dict(status="eligible", eligible=True, reasons=[])),
            calibration_evidence=dict(overall=dict(status="measured", evidence_sha256="a"*64)),
            source_hashes=dict(config_sha256="0" * 64, result_sha256="1" * 64, metrics_sha256="2" * 64),
        )

    fake_qc = dict(state="pass", export_allowed=True, coverage="full_voxel", failures=[], unresolved=[])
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
    monkeypatch.setattr(adjoint_design, "_offline_phase_plan", lambda *a, **kw: fake_plan)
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
        "    return dict(config={}, case_id='c', result_id='r', metrics=pt.metrics,",
        "                qualification=dict(physical=dict(passed=True), design=dict(status='eligible', eligible=True, reasons=[])),",
        "                calibration_evidence=dict(overall=dict(status='measured', evidence_sha256='a'*64)))",
        "qc = dict(state='pass', export_allowed=True, coverage='full_voxel', failures=[], unresolved=[])",
        "plan = types.SimpleNamespace(preview=dict(export_allowed=True, stamp=dict(integrity='result_verified'), qc=qc, warnings_zh=[], warning_sha256=None))",
        "def fake_wb(pl, b, **kw):",
        "    b.mkdir(); (b / 'provenance.json').write_text('{}', encoding='utf-8')",
        "    return dict(files=[{'name': f'f{i}'} for i in range(14)], provenance_sha256='a'*64, plan_sha256='b'*64)",
        "adjoint_design._official = fake_off",
        "adjoint_design._quality = lambda c, s: qc",
        "adjoint_design.coarea_audit = lambda t: {}",
        "adjoint_design._offline_phase_plan = lambda *a, **kw: plan",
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
        "    return dict(config={}, case_id='c', result_id='r', metrics=pt.metrics,",
        "                qualification=dict(physical=dict(passed=True), design=dict(status='eligible', eligible=True, reasons=[])),",
        "                calibration_evidence=dict(overall=dict(status='measured', evidence_sha256='a'*64)))",
        "qc = dict(state='pass', export_allowed=True, coverage='full_voxel', failures=[], unresolved=[])",
        "plan = types.SimpleNamespace(preview=dict(export_allowed=True, stamp=dict(integrity='result_verified'), qc=qc, warnings_zh=[], warning_sha256=None))",
        "def fake_wb(pl, b, **kw):",
        "    b.mkdir(); (b / 'provenance.json').write_text('{}', encoding='utf-8')",
        "    return dict(files=[{'name': f'f{i}'} for i in range(14)], provenance_sha256='a'*64, plan_sha256='b'*64)",
        "adjoint_design._official = fake_off",
        "adjoint_design._quality = lambda c, s: qc",
        "adjoint_design.coarea_audit = lambda t: {}",
        "adjoint_design._offline_phase_plan = lambda *a, **kw: plan",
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
