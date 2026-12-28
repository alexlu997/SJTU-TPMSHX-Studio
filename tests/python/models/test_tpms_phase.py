"""Independent numerical references for the unwrapped phase and normal maps."""

import math
from itertools import product

import numpy as np
import pytest
from scipy import integrate, optimize, sparse
from scipy.sparse.linalg import spsolve

from tm1.physical_models.continuous_field import from_decision_vector
from tm1.physical_models.tpms_geometry import _C_from_tL
from tm1.physical_models.tpms_phase import (
    compare_plans,
    from_cell_fields,
    from_control_field,
    solve_phase,
    sample_phase_walls,
    cancel_flag,
)

D = (182.0, 42.0, 42.0)


def coupled(shape):
    x, y, z = np.ogrid[
        0 : np.pi : complex(shape[0] * 1j),
        0 : np.pi : complex(shape[1] * 1j),
        0 : np.pi : complex(shape[2] * 1j),
    ]
    cell = 7 + 0.25 * np.sin(2 * x) * np.cos(y) * np.sin(z)
    wall = 0.55 + 0.04 * np.cos(x) * np.sin(y) * np.cos(z)
    return solve_phase(D, cell, wall)


@pytest.mark.parametrize("topology", ("Gyroid", "Diamond"))
@pytest.mark.parametrize("shape", [(2, 2, 2), (9, 4, 7), (6, 5, 12)])
def test_p01_uniform_and_varying_thickness(topology, shape):
    wall = np.random.default_rng(3).uniform(0.3, 0.6, shape)
    plan = solve_phase(D, 7.0, wall, topology=topology)
    for d, axis in enumerate(plan.axes):
        expected = np.broadcast_to(
            (2 * np.pi * axis / 7).reshape([-1 if j == d else 1 for j in range(3)]), shape
        )
        assert np.max(abs(plan.P[..., d] - expected)) <= 64 * np.finfo(float).eps * max(
            1.0, 2 * np.pi * D[d] / 7
        )
    assert np.array_equal(plan.P[0, 0, 0], np.zeros(3))
    assert np.all(plan.J == np.eye(3) * (2 * np.pi / 7))
    assert not any(a.flags.writeable for a in (plan.P, plan.J, plan.L, plan.t))
    assert plan.P[-1, 0, 0, 0] > 100
    data = plan.sample(np.array(list(product(*[(0.0, v) for v in D]))))
    np.testing.assert_allclose(data["J"], np.broadcast_to(np.eye(3) * (2 * np.pi / 7), (8, 3, 3)), atol=1e-13)
    assert np.allclose(data["f_lo"] - data["f_hi"], data["T"])


@pytest.mark.parametrize("d", range(3))
def test_p02_axis_permutation(d):
    dims = [42.0, 23.0, 11.0]
    dims[d] = 182.0
    x = np.linspace(0, 182, 49)
    L = np.moveaxis(np.broadcast_to(6 + x[:, None, None] / 91, (49, 9, 7)), 0, d)
    plan = solve_phase(dims, L, 0.6)
    truth = 2 * math.pi * 91 * np.log1p(x / 546)
    np.testing.assert_allclose(np.moveaxis(plan.P[..., d], d, 0)[:, 0, 0], truth, rtol=0, atol=1e-11)
    assert np.all(plan.J[..., d, d] == math.tau / L)
    assert max(plan.residuals) < 1e-11
    assert np.max(np.abs(plan.J[..., (d + 1) % 3, d])) > 0.001


@pytest.mark.parametrize("order", [1, 2, 3])
def test_p02_actual_clipped_integral(order):
    fc = from_decision_vector(
        [4.0, 7.0, 5.0, 8.0, 5.0, *(0.3,) * 5],
        "Diamond",
        1.0,
        0.182,
        0.042,
        5,
        1,
        spline_order=order,
        L_bounds=(4.6, 7.5),
    )
    plan = from_control_field(fc, [19, 9, 7], depth_mm=42)

    def integrand(x):
        return math.tau / fc.evaluate_axes([x / 1000], [0.01])[0][0, 0]

    from scipy.interpolate import make_interp_spline

    raw = make_interp_spline(fc.ctrl_x * 1000, fc.L_ctrl[:, 0], k=order)
    xs = np.linspace(0, 182, 1001)
    cuts = list(raw.t)
    for clip in fc.L_bounds:
        for j in np.flatnonzero(np.diff(raw(xs) > clip)):
            cuts.append(optimize.brentq(lambda u: raw(u) - clip, xs[j], xs[j + 1]))
    for i, x in enumerate(plan.axes[0][1:], 1):
        truth = integrate.quad(
            integrand, 0.0, x, points=[c for c in cuts if 0 < c < x], limit=500, epsabs=2e-12, epsrel=1e-13
        )[0]
        assert plan.P[i, 0, 0, 0] == pytest.approx(truth, abs=1e-11, rel=1e-11)


@pytest.mark.parametrize("mode", ("xyz", "x", "y", "z"))
def test_p03_anchored_edge_system(mode):
    shape = (9, 7, 5)
    if mode == "xyz":
        plan = coupled(shape)
    else:
        d = "xyz".index(mode)
        x = np.indices(shape)[d] * (D[d] / (shape[d] - 1))
        plan = solve_phase(D, 6 + 2 * x / D[d], 0.6)
    ids = np.arange(plan.L.size).reshape(plan.L.shape)
    edges, targets, weights = [], [], []
    coordinates = np.stack(np.meshgrid(*plan.axes, indexing="ij"), axis=-1).reshape(-1, 3)
    for v in np.ndindex(ids.shape):
        for d, h in enumerate(plan.steps):
            if v[d] + 1 == ids.shape[d]:
                continue
            w = list(v)
            w[d] += 1
            w = tuple(w)
            edges.append((ids[v], ids[w]))
            weights.append(
                math.prod(0.5 if v[j] in (0, ids.shape[j] - 1) else 1.0 for j in range(3) if j != d) / h**2
            )
            a, b = plan.L[v], plan.L[w]
            target = h * math.tau * (1 / a if a == b else math.log1p((b - a) / a) / (b - a))
            targets.append(np.eye(3)[d] * target)
    rows = np.arange(len(edges)).repeat(2)
    incidence = sparse.csr_matrix((np.tile([-1.0, 1.0], len(edges)), (rows, np.ravel(edges))))
    A = incidence[:, 1:]
    W = sparse.diags(weights)
    reference = spsolve((A.T @ W @ A).tocsc(), A.T @ W @ targets)
    solution = plan.P.reshape(-1, 3)
    np.testing.assert_allclose(solution[1:], reference, rtol=0, atol=1e-10)

    def energy(p):
        return np.sum(np.asarray(weights)[:, None] * (incidence @ p - targets) ** 2)

    assert energy(solution) <= energy(coordinates * math.tau / plan.L.reshape(-1, 1))
    assert max(plan.residuals) < 1e-11 and plan.gradient_residual > 0.01


def test_p03_nested_hermite_accuracy():
    grids = [coupled((48 * n + 1, 12 * n + 1, 12 * n + 1)) for n in (1, 2, 4)]
    errors = [compare_plans(a, b) for a, b in zip(grids, grids[1:])]
    assert errors[1]["passed"]
    assert errors[1]["max_phase_rad"] < errors[0]["max_phase_rad"]
    assert errors[1]["relative_J"] < errors[0]["relative_J"]
    for plan in grids:
        B = plan.J * plan.L[..., None, None] / math.tau
        determinant = np.linalg.det(B)
        assert determinant.min() > 0.85 and determinant.max() < 1.15
        assert np.max(abs(1 / np.linalg.norm(B, axis=-1) - 1)) < 0.05
        assert np.linalg.cond(B).max() < 1.15


def test_p04_cell_reconstruction_and_depth():
    x, y, z = np.array([2.0, 12.0, 35.0]), np.array([1.0, 8.0]), np.array([1.5, 3.0, 4.0])
    L = np.broadcast_to(np.array([6.0, 7.0, 8.0])[:, None, None], (3, 2, 3))
    plan = from_cell_fields((40, 9, 7), (x, y, z), L, 0.6)
    assert plan.source == "cell_reconstruction"
    np.testing.assert_allclose(plan.L[[0, -1], 0, 0], [6, 8])
    expected = math.tau * (2 / 6 + 10 * math.log(7 / 6) + 23 * math.log(8 / 7) + 5 / 8)
    assert plan.P[-1, 0, 0, 0] == pytest.approx(expected, abs=1e-11)
    for wrong in (x[::-1], x * 2, [0.0, 12.0, 35.0]):
        with pytest.raises(ValueError):
            from_cell_fields((40, 9, 7), (wrong, y, z), L, 0.6)
    fc = from_decision_vector([6.0, 8.0, 0.4, 0.4], "Gyroid", 1.0, 0.04, 0.02, 2, 1)
    with pytest.raises(ValueError):
        from_control_field(fc)
    from tm1.physical_models.tpms_phase import check_refinement, compare_plans
    positive, negative = (from_control_field(fc, depth_mm=7.0, delta=d) for d in (0.1, -0.1))
    assert positive.delta == 0.1 and negative.delta == -0.1
    assert positive.phase_plan_sha256 != negative.phase_plan_sha256
    assert check_refinement(positive, fc)["direction"] == "finer"
    with pytest.raises(ValueError):
        compare_plans(positive, negative)
    for bad in (True, None, "0", np.nan, np.inf, [0.1], np.array(0.1)):
        with pytest.raises(ValueError):
            from_control_field(fc, depth_mm=7.0, delta=bad)
    p = from_control_field(fc, depth_mm=7.0)
    assert not np.allclose(p.P[:, :, -1, 2], math.tau * 7 / p.L[:, :, -1])


def _carrier(topology, p):
    x, y, z = np.sin(p)
    a, b, c = np.cos(p)
    return x * b + y * c + z * a if topology == "Gyroid" else x * y * z + x * b * c + a * y * c + a * b * z


@pytest.mark.parametrize("topology", ("Gyroid", "Diamond"))
@pytest.mark.parametrize("delta", [-0.1, 0.0, 0.1])
def test_w01_transpose_and_linear_extension(topology, delta):
    base = coupled((9, 7, 5))
    plan = solve_phase(D, base.L, base.t, topology=topology, delta=delta)
    rng = np.random.default_rng(71)
    pts = rng.uniform([1, 1, 1], np.array(D) - 1, (32, 3))
    for direction in product((-1, 0, 1), repeat=3):
        pts = np.vstack(
            [
                pts,
                np.where(
                    np.array(direction) == 0,
                    [35.1, 3.1, 16.1],
                    np.where(np.array(direction) == 1, np.array(D) + 0.2, -0.2),
                ),
            ]
        )
    sample = plan.sample(pts, walls=False)
    q = np.array([_carrier(topology, p) - delta for p in sample["P"]])
    np.testing.assert_allclose(q, sample["q"], atol=1e-13)
    for i, e in enumerate(np.eye(3) * 1e-5):
        left, right = (plan.sample(pts + s * e, walls=False) for s in (-1, 1))
        np.testing.assert_allclose((right["q"] - left["q"]) / 2e-5, sample["g"][:, i], atol=1e-6, rtol=1e-6)
        np.testing.assert_allclose((right["P"] - left["P"]) / 2e-5, sample["J"][:, :, i], atol=1e-7)
    assert np.isfinite(plan.sample(pts)["F"]).all()


@pytest.mark.parametrize(
    "topology,old,first", [("Gyroid", 0.5306316173, 0.5817132546), ("Diamond", 0.5183138877, 0.5775950662)]
)
def test_w02_diagonal_and_kkt(topology, old, first):
    plan = solve_phase([14] * 3, 7.0, 0.6, topology=topology)
    C = _C_from_tL(topology, 0.6 / 7)
    direction = np.ones(3) / math.sqrt(3)

    def q(s):
        return _carrier(topology, s * direction * math.tau / 7)

    def G(s):
        return (q(s + 1e-5) - q(s - 1e-5)) / 2e-5

    for func, ref in ((lambda s: q(s) - C, old), (lambda s: q(s) - 0.3 * G(s), first)):
        assert 2 * optimize.brentq(func, 0, 0.5) == pytest.approx(ref, abs=1e-9)
    for sign in (-1.0, 1.0):
        pt = 7 + sign * 0.3 * direction
        w = plan.sample([pt])
        assert abs(w["F"][0]) < 1e-12
        assert w["d"][0] == pytest.approx(sign * 0.3)

    def objective(y):
        return _carrier(topology, y * math.tau / 7)

    for pt in np.random.default_rng(73).uniform(5, 9, (16, 3)):
        w = plan.sample([pt])
        if abs(w["d"][0]) > 0.31:
            continue

        def kkt(v):
            grad = np.array([(objective(v[:3] + e) - objective(v[:3] - e)) / 2e-6 for e in np.eye(3) * 1e-6])
            return np.r_[v[:3] - pt + v[3] * grad, objective(v[:3])]

        roots = [optimize.root(kkt, np.r_[pt + step, 0.0]) for step in (0.0, 0.1, -0.1)]
        dist = min(np.linalg.norm(r.x[:3] - pt) for r in roots if r.success)
        assert abs(abs(w["d"][0]) - dist) < 0.0001
    if topology == "Gyroid":
        critical = plan.sample([[0.875] * 3])
        assert critical["F"][0] > 0


def test_limits_and_cancellation():
    with pytest.raises(ValueError):
        solve_phase(D, 7.0, 0.6, counts=[100, 100, 101])
    with pytest.raises(ValueError):
        solve_phase(D, 7.0, 0.6, iterations=5)
    with pytest.raises(ValueError):
        solve_phase(D, 7.0, 0.6, workers=9)
    p = solve_phase(D, 7.0, 0.6)
    flag = cancel_flag()
    flag.cancel()
    with pytest.raises(RuntimeError, match="cancel"):
        sample_phase_walls(p, p.axes, cancel=flag)


def test_p02_weak_gradient_does_not_cancel_the_corrected_potential():
    cell = np.broadcast_to(np.linspace(7.0, 7.0 + 1e-9, 33)[:, None, None], (33, 9, 9))
    plan = solve_phase(D, cell, 0.6)
    assert max(plan.residuals) < 1e-11
    assert plan.P[-1, 0, 0, 0] == pytest.approx(math.tau * 182.0 / (7.0 + 0.5e-9), abs=1e-11, rel=0)


@pytest.mark.parametrize("topology", ("Gyroid", "Diamond"))
@pytest.mark.parametrize("iterations", (4, 8, 12))
def test_w02_footpoint_thickness_for_each_fixed_iteration_count(topology, iterations):
    # At the central period crossing, the mid-surface normal is (1,1,1)/sqrt(3).
    t = np.linspace(0.45, 0.65, 5)[:, None, None] * np.ones((5, 3, 3))
    plan = solve_phase([14.0] * 3, 7.0, t, topology=topology, iterations=iterations)
    unit = np.ones(3) / np.sqrt(3)
    distances = []
    for sign in (-1.0, 1.0):

        def wall(s):
            return plan.sample([7.0 + sign * s * unit])["F"][0]

        d = optimize.brentq(wall, 0.1, 0.4)
        result = plan.sample([7.0 + sign * d * unit])
        assert result["T"][0] == pytest.approx(0.55, abs=1e-9)
        assert result["resolved"][0]
        assert abs(result["T"][0] - result["t"][0]) > 0.001
        distances.append(d)
    assert sum(distances) == pytest.approx(0.55, rel=0.002)


def test_s3_02_source_fidelity_catches_aliased_t_and_L_extrema():
    from tm1.physical_models.tpms_phase import check_refinement

    # 5-point alternating t missed by both 2^3 and 3^3
    fc5 = from_decision_vector(
        [7.0] * 5 + [0.6, 0.3, 0.6, 0.3, 0.6],
        "Gyroid", 16.0, 0.007, 0.007, 5, 1, n_ctrl_z=1, Lz_domain=0.007,
        symmetric_y=False, spline_order=1, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    p2 = from_control_field(fc5, (2, 2, 2), delta=0.12)
    r2 = check_refinement(p2, fc5)
    assert not r2["passed"]
    assert r2["source_relative_t"] > 0.9
    assert "x" in r2["refine_axes"]
    p5 = from_control_field(fc5, (5, 5, 5), delta=0.12)
    assert check_refinement(p5, fc5)["passed"]

    # 9-point alternating t missed by both 3^3 and 5^3
    fc9t = from_decision_vector(
        [7.0] * 9 + [0.6, 0.3, 0.6, 0.3, 0.6, 0.3, 0.6, 0.3, 0.6],
        "Gyroid", 16.0, 0.007, 0.007, 9, 1, n_ctrl_z=1, Lz_domain=0.007,
        symmetric_y=False, spline_order=1, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    r3t = check_refinement(from_control_field(fc9t, (3, 3, 3), delta=0.12), fc9t)
    assert not r3t["passed"] and r3t["source_relative_t"] > 0.9 and "x" in r3t["refine_axes"]

    # 9x9 alternating L missed by both 3^3 and 5^3
    L9 = np.full((9, 9), 7.0)
    L9[1::2, 1::2] = 5.5
    fc9L = from_decision_vector(
        np.r_[L9.ravel(), np.full(81, 0.6)],
        "Gyroid", 16.0, 0.028, 0.028, 9, 9, symmetric_y=False, spline_order=1,
        L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    r3L = check_refinement(from_control_field(fc9L, (3, 3, 3), depth_mm=14.0, delta=0.12), fc9L)
    assert not r3L["passed"]
    assert r3L["source_relative_L"] > 0.25
    assert r3L["max_phase_rad"] > 0.01
    assert set(r3L["refine_axes"]) >= {"x", "y"}

    # Uniform field remains analytic and passing
    fc_u = from_decision_vector(
        [7.0, 0.5], "Gyroid", 16.0, 0.007, 0.007, 1, 1, n_ctrl_z=1, Lz_domain=0.007,
        symmetric_y=False, spline_order=1, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    ru = check_refinement(from_control_field(fc_u, (2, 2, 2)), fc_u)
    assert ru["passed"] and ru["direction"] == "analytic"


@pytest.mark.parametrize(
    "order,w,n,expected_err",
    [
        (2, [0.34, 0.30, 0.52], 9, 0.0144),
        (3, [0.30, 0.33, 0.47, 0.54], 9, 0.0140),
        (2, [0.35, 0.30, 0.48, 0.37, 0.58], 17, 0.0160),
        (2, [0.59, 0.60, 0.45], 5, 0.0124),
    ],
)
def test_r2_01_clipped_high_order_splines_caught_exactly(order, w, n, expected_err):
    from tm1.physical_models.tpms_phase import check_refinement

    fc = from_decision_vector(
        [7.0] * len(w) + w,
        "Gyroid", 16.0, 0.007, 0.007, len(w), 1, n_ctrl_z=1, Lz_domain=0.007,
        symmetric_y=False, spline_order=order, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    bad = check_refinement(from_control_field(fc, (n, n, n), delta=0.12), fc)
    assert not bad["passed"]
    assert bad["source_relative_t"] >= expected_err
    assert "x" in bad["refine_axes"]
    fine = check_refinement(from_control_field(fc, (65, 3, 3), delta=0.12), fc)
    assert fine["passed"] and fine["source_relative_t"] <= 0.01


def test_r2_p2_01_linear_cubic_25_grid_and_multiaxis_bernstein():
    from tm1.physical_models.tpms_phase import check_refinement

    fc25 = from_decision_vector(
        [7.0] * 5 + [0.31, 0.3675, 0.425, 0.4825, 0.54],
        "Gyroid", 16.0, 0.007, 0.007, 5, 1, n_ctrl_z=1, Lz_domain=0.007,
        symmetric_y=False, spline_order=3, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    r25 = check_refinement(from_control_field(fc25, (25, 25, 25), delta=0.12), fc25)
    assert r25["passed"] and r25["source_relative_t"] < 1e-12

    # 2D quadratic spline with clip kink in (x, y)
    t2d = np.array([[0.34, 0.30, 0.52], [0.30, 0.30, 0.45], [0.52, 0.45, 0.58]])
    fc2d = from_decision_vector(
        np.r_[np.full(9, 7.0), t2d.ravel()],
        "Gyroid", 16.0, 0.014, 0.014, 3, 3, symmetric_y=False, spline_order=2,
        L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    r_coarse = check_refinement(from_control_field(fc2d, (5, 5, 3), depth_mm=7.0, delta=0.12), fc2d)
    assert not r_coarse["passed"] and r_coarse["source_relative_t"] > 0.01
    r_fine = check_refinement(from_control_field(fc2d, (33, 33, 3), depth_mm=7.0, delta=0.12), fc2d)
    assert r_fine["passed"]


@pytest.mark.parametrize("order", [1, 2])
@pytest.mark.parametrize("m", [2, 3])
def test_r3_01_repeated_constant_control_layers_finite_and_pass(order, m):
    import json
    from dataclasses import replace
    from tm1.physical_models.tpms_phase import check_refinement

    base = np.array([0.40, 0.43, 0.43, 0.46]).reshape(2, 2)
    t3 = np.repeat(base[:, :, None], m, axis=2)
    L3 = np.full_like(t3, 7.0)
    fc_t = from_decision_vector(
        np.r_[L3.ravel(), t3.ravel()],
        "Gyroid", 16.0, 0.007, 0.007, 2, 2, n_ctrl_z=m, Lz_domain=0.007,
        symmetric_y=False, spline_order=order, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    plan_t = from_control_field(fc_t, (9, 9, 9), delta=0.0)
    res_t = check_refinement(plan_t, fc_t)
    assert res_t["passed"] and math.isfinite(res_t["source_relative_t"]) and res_t["source_relative_t"] < 1e-10
    json.dumps(res_t, allow_nan=False)

    # Also test repeated constant layer along x (active y, z) for L
    base_L = np.array([6.0, 6.5, 6.5, 7.2]).reshape(2, 2)
    L3x = np.repeat(base_L[None, :, :], m, axis=0)
    t3x = np.full_like(L3x, 0.45)
    fc_L = from_decision_vector(
        np.r_[L3x.ravel(), t3x.ravel()],
        "Gyroid", 16.0, 0.014, 0.014, m, 2, n_ctrl_z=2, Lz_domain=0.014,
        symmetric_y=False, spline_order=order, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    plan_L = from_control_field(fc_L, (9, 9, 9), delta=0.0)
    res_L = check_refinement(plan_L, fc_L)
    assert res_L["passed"] and math.isfinite(res_L["source_relative_L"]) and res_L["source_relative_L"] < 1e-10
    json.dumps(res_L, allow_nan=False)

    # A genuinely tampered inactive layer (>1% deviation) must still fail with a finite error, never inf.
    tampered = plan_t.t.copy()
    tampered[:, :, -1] *= 1.05
    tampered.flags.writeable = False
    bad = check_refinement(replace(plan_t, t=tampered), fc_t)
    assert not bad["passed"] and math.isfinite(bad["source_relative_t"]) and bad["source_relative_t"] > 0.04


def test_r3_02_triaxial_57_cubic_streaming_and_prompt_cancel():
    import time
    import tracemalloc
    from tm1.physical_models.tpms_phase import _certified_multiaxis_error

    grid = np.meshgrid(np.arange(4), np.arange(4), np.arange(4), indexing="ij")
    t_ctrl = 0.4 + 0.02 * (grid[0] + grid[1] + grid[2]) / 3.0
    L_ctrl = np.full((4, 4, 4), 7.0)
    fc = from_decision_vector(
        np.r_[L_ctrl.ravel(), t_ctrl.ravel()],
        "Gyroid", 16.0, 0.014, 0.014, 4, 4, n_ctrl_z=4, Lz_domain=0.014,
        symmetric_y=False, spline_order=3, L_bounds=(4.0, 8.0), t_bounds=(0.3, 0.6),
    )
    plan = from_control_field(fc, (57, 57, 57), delta=0.0)
    tracemalloc.start()
    try:
        t0 = time.monotonic()
        err, ok = _certified_multiaxis_error(plan, fc, "t", (0, 1, 2))
        elapsed = time.monotonic() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert ok and math.isfinite(err) and err <= 0.01
    # Streaming keeps peak Python allocation far below the 647 MiB regression even on slow 2-vCPU CI runners.
    assert peak_bytes < 32 * 1024 * 1024
    assert elapsed < 20.0

    class AfterCancel:
        def __init__(self, limit):
            self.n = 0
            self.limit = limit

        def cancelled(self):
            self.n += 1
            return self.n > self.limit

    t1 = time.monotonic()
    with pytest.raises(RuntimeError, match="phase sampling cancelled"):
        _certified_multiaxis_error(plan, fc, "t", (0, 1, 2), cancel=AfterCancel(3))
    assert time.monotonic() - t1 < 1.0
