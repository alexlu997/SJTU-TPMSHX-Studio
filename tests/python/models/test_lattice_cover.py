"""Exercise the continuous gate with real native kernels and analytic counterexamples."""

from dataclasses import replace
import math

import numpy as np
import pytest

from tm1.cpp_interface import extensions
from tm1.physical_models.tpms_phase import cancel_flag, solve_phase
from tm1.postprocess import lattice_cover as cover, lattice_qc as qc
from tm1.postprocess.lattice_tube import tube_bound


def test_full_face_and_thread_determinism():
    assert extensions.require_phase_capability() == 3
    p = solve_phase([7] * 3, 7.0, 0.6)
    ports = [
        dict(
            role="inlet" if not i else "outlet",
            side=side,
            face="x_max" if i else "x_min",
            flow=[1, 0, 0],
            ranges_mm=[[7 * i, 7 * i], [0, 7], [0, 7]],
        )
        for side in "AB"
        for i in (0, 1)
    ]
    first = qc.quality_check(p, ports=ports)
    other = qc.quality_check(replace(p, workers=4), ports=ports)
    g = first["continuous_topology"]
    assert (
        g == other["continuous_topology"]
        and first["fragment_audit"] == other["fragment_audit"]
    )
    assert g["certified"] and g["unresolved_boxes"] == 0 and g["cross_flow"] is False
    assert set(g["faces"]) == set(cover.FACES)
    assert all(v["boxes_evaluated"] > 0 for v in g["faces"].values())
    assert all(k > 0 for k in g["leaf_counts"].values())
    assert g["components_continuous"] == {"A": 1, "B": 1, "S": 3}
    assert [v["port_index"] for v in g["openings"]] == list(range(4))
    for v in g["openings"]:
        assert v["root"] == g["main"][v["side"]]
        assert v["radius_lower_mm"] > 0


@pytest.mark.parametrize("missing", [0, 1])
def test_missing_anchor_preserves_the_original_port_number(missing):
    p = solve_phase([7] * 3, 7.0, 0.6)
    ports = [
        dict(side=side, role="outlet" if i else "inlet", face="x_max" if i else "x_min",
             flow=[1, 0, 0], ranges_mm=[[7*i, 7*i], [0, 7], [0, 7]])
        for side in "AB" for i in (0, 1)
    ]
    if missing:
        ports[0], ports[1] = ports[1], ports[0]
        ports[0].update(role="inlet", flow=[-1, 0, 0])
        ports[1].update(role="outlet", flow=[-1, 0, 0])
    ports[missing]["ranges_mm"][1:] = [[0, 4.2], [0, 0.06]]
    result = qc.quality_check(p, ports=ports)
    graph = result["continuous_topology"]
    assert result["ports"][missing]["connected_mm2"] > 0
    assert graph["reason"] == "missing_strict_anchor" and not result["export_allowed"]
    assert [v["port_index"] for v in graph["openings"]] == [i for i in range(4) if i != missing]
    for witness in graph["openings"]:
        port = ports[witness["port_index"]]
        assert witness["xyz_mm"][0] == port["ranges_mm"][0][0]
        assert witness["side"] == port["side"]


def test_physical_vertex_tangent_and_subvoxel_pocket():
    # Along (1,1,1) the zero at one period has a diagonal normal. A new
    # clipped component first appears at the upper corner of the box.
    from decimal import Decimal, localcontext

    cases = []
    for delta in (-1e-5, 0.0, 1e-5):
        d = 7 + (0.3 + delta) / math.sqrt(3)
        # Evaluate the independent analytic foot with 70 decimal digits.
        with localcontext() as context:
            context.prec = 70
            tau = Decimal("6.2831853071795864769252867665590057683943387987502116419498891846156328")
            foot = tau / Decimal(math.tau / 7)
            gap = (Decimal(d) - foot) * Decimal(3).sqrt() - Decimal(0.3)
            assert abs(gap - Decimal(delta)) < Decimal("2e-15")
        p = solve_phase([d] * 3, 7.0, 0.6)
        cases.append(qc.quality_check(p))
    outside, tangent, pocket = cases
    assert tangent["continuous_topology"]["reason"] == "cover_depth"
    assert "continuous_topology_unresolved" in tangent["unresolved"]
    assert not tangent["export_allowed"]
    assert (
        outside["components"]["6"]["B"]["count"]
        == pocket["components"]["6"]["B"]["count"]
        == 1
    )
    assert outside["continuous_topology"]["components_continuous"]["B"] == 1
    assert pocket["continuous_topology"]["components_continuous"]["B"] == 2
    assert "B_cut_fragments" in pocket["warnings"]
    assert not qc.quality_check(p, standalone=True)["export_allowed"]


def test_exterior_cannot_merge_components_or_ports():
    p = solve_phase([7] * 3, 7, 0.30, delta=0.55)
    opening = dict(
        side="A",
        role="inlet",
        face="x_min",
        flow=[1, 0, 0],
        ranges_mm=[[0, 0], [0, 0.06], [0, 0.06]],
    )
    n = qc.sampling_plan(p)["counts"]
    stats, _ = qc.voxel_scan(p, n)
    graph, _ = cover.continuous_topology(p, tube_bound(p), stats, n, ports=[opening])
    assert graph["components_continuous"]["A"] == 2
    assert not graph["certified"] and not graph["openings"]
    assert "port_blocked_0" in qc.quality_check(p, ports=[opening])["failures"]


def test_subvoxel_cavity_invalidates_normal_tube():
    # Insert a compact negative pocket in a positive region. The two zero
    # crossings are closer than the wall width. No center sample can certify it.
    p = solve_phase([0.04] * 3, 7.0, 0.6, counts=[5] * 3)
    phase = np.zeros_like(p.P)
    phase[..., 0] = 0.4
    phase[0, 0, 0, 0] = 0.0
    phase[2, 2, 2, 0] = -0.4
    bad = replace(p, P=phase, J=np.zeros_like(p.J), constant_k=0.0)
    assert bad.sample([[0.02] * 3], walls=False)["q"][0] < 0
    assert bad.sample([[0.01] * 3, [0.03] * 3], walls=False)["q"].min() > 0
    proof = tube_bound(bad)
    graph, _ = cover.continuous_topology(bad, proof, {}, [1] * 3)
    assert not graph["certified"] and graph["reason"] == "tube_unresolved"
    assert not qc.quality_check(bad)["export_allowed"]


def test_subvoxel_perforation_breaks_positive_thickness():
    # A negative half-width at the central zero removes material from both
    # sides of the sheet. This field violates the analytic separation premise.
    p = solve_phase([7.0] * 3, 7, 0.6, counts=[5] * 3)
    t = p.t.copy()
    t[2, 2, 2] = -1e-6
    # The diagonal normal at (pi,pi,pi) crosses the puncture. All adjacent
    # vertices of the nodal field retain the full width.
    x = np.broadcast_to(np.array([3.1, 3.5, 3.9])[:, None], (3, 3))
    sampled = p.sample(x)
    assert sampled["q"][0] < 0 < sampled["q"][2]
    assert abs(sampled["q"][1]) < 1e-14
    bad = replace(p, t=t, constant_t=0.0)
    with pytest.raises(ValueError, match="invalid_tube_grid"):
        tube_bound(bad)
    assert not qc.quality_check(bad)["export_allowed"]


def test_periodic_proof_does_not_join_exterior_corners():
    p = solve_phase([14, 7, 7], 7.0, 0.6)
    g = qc.quality_check(p)["continuous_topology"]
    assert g["tiles"] == [2, 1, 1]
    assert g["components_continuous"] == {"A": 1, "B": 1, "S": 3}
    closed = [v["face_mask"] for v in g["regions"] if v["phase"] == "S"]
    assert sorted(closed) == [21, 42, 63]


def test_capacity_depth_and_cancel():
    p = solve_phase([7] * 3, 7, 0.6)
    n = [35] * 3
    stats, _ = qc.voxel_scan(p, n)
    proof = tube_bound(p)
    for kwargs in [dict(box_limit=1), dict(byte_limit=512), dict(max_depth=0)]:
        g, _ = cover.continuous_topology(p, proof, stats, n, **kwargs)
        assert not g["certified"] and g["unresolved_boxes"] > 0
    stop = cancel_flag()
    stop.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        cover.continuous_topology(p, proof, stats, n, cancel=stop)
    blocked = qc.quality_check(p, voxel_limit=math.prod(n))
    assert (
        "continuous_topology_unresolved" in blocked["unresolved"]
        and not blocked["export_allowed"]
    )


def test_uncovered_preflight_has_a_specific_reason():
    p = solve_phase([7] * 3, 7, 0.6)
    for kwargs, reason in (
        ({"byte_limit": 1024}, "qc_capacity"),
        ({"seconds": 0}, "qc_timeout"),
        ({"voxel_limit": 40_000}, "screening"),
    ):
        result = qc.quality_check(p, **kwargs)
        graph = result["continuous_topology"]
        assert graph["code"] == "continuous_topology_unresolved"
        assert graph["reason"] == reason
        assert not graph["certified"] and not result["export_allowed"]
