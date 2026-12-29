"""Use exact controls and independent focal, fold and process counterexamples."""

from dataclasses import replace
from fractions import Fraction
from itertools import product
import math

import numpy as np
import pytest

from tm1.physical_models.tpms_phase import cancel_flag, solve_phase
from tm1.postprocess.lattice_qc import thickness
from tm1.postprocess.lattice_tube import _net, tube_bound

TOPOLOGIES = ("Gyroid", "Diamond")
PERIODS = (4.5, 5.0, 6.0, 8.0)


def gradient(index, limits, topology, high=0.425):
    x, y, z = np.meshgrid(*(np.linspace(0, 1, n) for n in (49, 25, 25)), indexing="ij")
    v = (
        (x + 0.4 * y + 0.25 * z) / 1.65,
        0.6 * np.cos(math.tau * x)
        + 0.25 * np.cos(math.pi * y)
        + 0.15 * np.sin(math.pi * z),
        np.cos(math.tau * x) * np.cos(math.pi * y) * np.cos(math.pi * z),
        0.35 * np.cos(2 * math.tau * x)
        + 0.45 * np.cos(math.tau * y)
        + 0.20 * np.cos(math.tau * z),
    )[index]
    q = (v - v.min()) / np.ptp(v)
    L = limits[0] + (limits[1] - limits[0]) * q
    t = 0.342 + (high - 0.342) * (q if index % 2 == 0 else 1 - q)
    return solve_phase([48, 24, 24], L, t, topology=topology, workers=4)


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("limits", [(5.07, 6.2), (4.5, 6.0), (6.0, 8.0), (4.5, 8.0)])
@pytest.mark.parametrize("index", range(4))
def test_gradient_matrix(index, limits, topology):
    plan = gradient(index, limits, topology)
    proof = tube_bound(plan)
    assert proof["certified"] and proof["clearance_lower_mm"] == plan.t_min
    assert proof["tube"]["grid_with_extension"] == [50, 26, 26]
    assert proof["tube"]["min_margin_lower_mm"] > 0
    assert proof["tube"]["nonpositive_count"] == 0


@pytest.mark.parametrize("high, passed, count", [(0.55, True, 0), (0.60, False, 12)])
def test_chord_requires_neighboring_cells(high, passed, count):
    plan = gradient(2, (4.5, 8.0), "Gyroid", high)
    proof = tube_bound(plan)
    assert proof["tube"]["method"] == "local_h2"
    assert proof["tube"]["nonpositive_count"] == count
    assert proof["reach_lower_mm"] < 0.5 * plan.radius
    assert proof["certified"] is passed


@pytest.mark.parametrize("period", PERIODS)
@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_crossing_or_focal_distance(period, topology):
    t = (0.45 if topology == "Gyroid" else 0.37) * period
    plan = solve_phase([period] * 3, period, t, topology=topology)
    assert not tube_bound(plan)["certified"]


@pytest.mark.parametrize("M", [20, 25, 35])
def test_nonlocal_fold(M):
    p = solve_phase([0.4] * 3, 5.0, 0.4, counts=(5,) * 3)
    x = np.stack(np.meshgrid(*p.axes, indexing="ij"), axis=3)
    a = np.maximum(x - 0.1, 0)
    folded = replace(
        p, constant_k=0, P=x - M * a**2, J=(1 - 2 * M * a)[..., None] * np.eye(3)
    )
    assert not tube_bound(folded)["certified"]


@pytest.mark.parametrize(
    "topology, delta", [("Gyroid", 1.5), ("Diamond", math.sqrt(2))]
)
def test_critical_value(topology, delta):
    p = solve_phase([7] * 3, 7.0, 0.3, topology=topology, delta=delta)
    assert not tube_bound(p)["certified"]


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("period", PERIODS)
def test_process_remains_independent(topology, period):
    plan = solve_phase([period] * 3, period, 0.28, topology=topology)
    wall = thickness(plan, min_wall_mm=0.30)
    assert wall["certified"] and wall["state"] == "fail"


def test_exact_outer_faces_edges_corners():
    i, j, k = np.indices((3, 4, 5))
    plan = solve_phase((2.3, 3.7, 5.1), 6.0 + i * 0.1 + j * 0.01, 0.3 + k * 0.02)
    cells = list(product(*[(-1, 1, n - 1) for n in plan.L.shape]))
    lo, hi, *_ = _net(plan, np.asarray(cells))
    for row, cell in enumerate(cells):
        for r in product(range(4), repeat=3):
            nodes, weights = [], []
            for d, (index, v) in enumerate(zip(cell, r)):
                n = plan.L.shape[d] - 1
                nodes.append(max(0, min(n, index + v // 2)))
                if index in (-1, n):
                    weights.append(
                        Fraction(plan.radius) * (v - 3 if index == -1 else v) / 3
                    )
                else:
                    weights.append(
                        Fraction(plan.domain_mm[d]) * (0, 1, -1, 0)[v] / (3 * n)
                    )
            for axis in range(3):
                idx = (*nodes, axis)
                exact = Fraction(plan.P[idx]) + sum(
                    Fraction(v) * w for v, w in zip(plan.J[idx], weights)
                )
                assert (
                    Fraction(lo[row, *r, axis]) <= exact <= Fraction(hi[row, *r, axis])
                )


def test_constant_k_variable_wall_and_limits():
    t = np.linspace(0.30, 0.45, 27).reshape(3, 3, 3)
    plan = solve_phase([7] * 3, 7, t)
    assert plan.constant_k > 0 and tube_bound(plan)["certified"]
    with pytest.raises(ValueError, match="qc_timeout"):
        tube_bound(plan, deadline=0)
    with pytest.raises(ValueError, match="qc_capacity"):
        tube_bound(plan, byte_limit=16)
    stop = cancel_flag()
    stop.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        tube_bound(plan, cancel=stop)


def test_equality_and_one_ulp_do_not_acquire_a_certificate():
    k = math.tau / 7
    threshold = math.sqrt(2) / k
    for t in (
        math.nextafter(threshold, 0),
        threshold,
        math.nextafter(threshold, math.inf),
    ):
        assert not tube_bound(solve_phase([7] * 3, 7, t))["certified"]
