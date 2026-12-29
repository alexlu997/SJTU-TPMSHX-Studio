"""Connectivity references, independent defects and closed graded surfaces."""

import numpy as np
import pytest
from scipy import ndimage

from tm1.physical_models.tpms_phase import solve_phase, from_cell_fields, cancel_flag
from tm1.postprocess import lattice_qc as qc
from tm1.postprocess.lattice_mesh import (
    extract_lattice_mesh_native,
    extract_lattice_mesh_vtk_reference,
    MeshLimitError,
)


@pytest.mark.parametrize("width", [1, 7, 32])
@pytest.mark.parametrize("axis", [0, 1, 2])
def test_q01_rle_matches_full_label(width, axis):
    labels = np.random.default_rng(426).integers(0, 3, (19, 11, 13), dtype=np.uint8)
    ports = np.zeros((*labels.shape, 4))
    ports[0, :, :, 0] = 0.5
    ports[-1, :, :, 1] = 0.25
    ports[:, 0, :, 2] = 0.5
    ports[:, :, -1, 3] = 0.125
    got = qc.connectivity(labels, scan_axis=axis, block_width=width, port_area=ports)
    for adj, rank in [("6", 1), ("26", 3)]:
        for k, phase in enumerate(("A", "B", "S", "void")):
            mask = labels == k if k < 3 else labels != 2
            values, count = ndimage.label(mask, ndimage.generate_binary_structure(3, rank))
            sizes = np.bincount(values.ravel())[1:]
            info = got[adj][phase]
            assert (info["count"], info["voxels"]) == (count, int(mask.sum()))
            assert info["main"]["voxels"] == max(sizes)
            for part in [*info["fragments"], info["main"]]:
                i = values.flat[part["first"]]
                index = values == i
                assert index.sum() == part["voxels"]
                assert np.flatnonzero(index)[0] == part["first"]
                assert list(np.array(np.nonzero(index)).min(axis=1)) == part["bbox_mm"][0]
                assert list(np.array(np.nonzero(index)).max(axis=1) + 1) == part["bbox_mm"][1]
                if k < 3:
                    assert np.array_equal(ports[index].sum(axis=0), part["port_area_mm2"])
            if k == 3:
                roots = [set(values[labels == code]) for code in (0, 1)]
                assert info["mixed_roots"] == len(roots[0] & roots[1])


def test_q02_mask_defects_and_diagonal():
    x, y, z = np.indices((21, 22, 23))
    solid = (x >= 8) & (x <= 12)
    mid = x - 10.0
    assert qc.inspect_mask(solid, mid)["state"] == "pass"
    hole = (y - 7) ** 2 + (z - 10) ** 2 <= 4
    assert "cross_flow" in qc.inspect_mask(solid & ~hole, mid, block_width=7, scan_axis=1)["failures"]
    detached = solid.copy()
    detached[2, 4, 6] = True
    assert "S_island" in qc.inspect_mask(detached, mid)["failures"]
    pocket = solid.copy()
    pocket[10, 4, 6] = False
    assert "A_island" in qc.inspect_mask(pocket, mid)["failures"]
    diagonal = np.ones((6,) * 3, dtype=bool)
    diagonal[0:3, 0:3, 0:3] = False
    diagonal[3:, 3:, 3:] = False
    review = qc.inspect_mask(diagonal, np.indices(diagonal.shape)[0] - 2.5, block_width=3)
    assert "diagonal_cross_flow" in review["unresolved"]
    assert review["state"] == "unresolved"


def test_q02_rotation_fold_thickness_and_missing_port():
    B = np.array([np.diag([1, 1, -1]), np.diag([1, 1, 1.5]), [[0, 1, 0], [-1, 0, 0], [0, 0, 1]]])
    metrics = qc.jacobian_metrics(B * 2 * np.pi, 1.0)
    assert metrics["determinant"][0] < 0 and metrics["condition"][1] > 1.3
    assert metrics["rotation_deg"][2] == 90
    plan = solve_phase([7] * 3, 7, 0.6)
    assert qc.quality_check(plan, min_wall_mm=0.601)["state"] == "fail"
    opening = dict(
        side="A", role="inlet", face="x_min", flow=[1, 0, 0], ranges_mm=[[0, 0], [0, 0.05], [0, 0.05]]
    )
    assert "port_blocked_0" in qc.quality_check(plan, ports=[opening])["failures"]
    assert qc.quality_check(plan, standalone=True)["state"] == "fail"
    assert not qc.quality_check(solve_phase([7] * 3, 7, 2.0))["export_allowed"]


@pytest.mark.parametrize("topology", ["Gyroid", "Diamond"])
def test_q01_coupled_and_clipped(topology):
    i, j, k = np.indices((5, 5, 5))
    p = solve_phase([7] * 3, 7 + 0.01 * i + 0.003 * k, 0.53 + 0.01 * j, topology=topology, workers=4)
    result = qc.quality_check(p)
    assert result["version"] == 2 and result["state"] == "warn"
    assert result["components"]["6"]["void"]["count"] == 2
    assert result["components"]["6"]["S"]["boundary_fragments"] >= 1
    assert result["wall"]["observed"] <= 0.002
    assert result["wall"]["min_normal_mm"] > 0.52
    assert result["manifold_seal"] == "not_modelled"
    assert result["distortion"]["checks"]["determinant"]["minimum"] > 0.85


def test_q03_capacity_thin_cancellation_and_shanghai():
    D = (182, 42, 42)
    p = solve_phase(D, 7, 0.6, workers=4)
    plan = qc.sampling_plan(p)
    assert plan["required_counts"] == [910, 210, 210] and plan["voxels"] == 40_131_000
    stats = qc.quality_check(p)
    assert stats["coverage"] == "full_voxel" and stats["state"] == "warn"
    assert stats["frontier_bytes"] < 64 << 20
    assert stats["components"]["6"]["S"]["count"] == 3
    assert [x["voxels"] for x in stats["components"]["6"]["S"]["fragments"]] == [4, 4]
    assert stats["wall"]["cell_coverage"] == 1
    assert stats["wall"]["same_sign_center_checks"] > 0
    for fragment in stats["components"]["6"]["S"]["fragments"]:
        assert [x["scale"] for x in fragment["refinements"]] == [2, 4]
        assert all(x["voxels"] > 0 for x in fragment["refinements"])
    assert qc.implicit_requirements(p, stats)["required_points"] == 40_558_631
    thin = solve_phase(D, 7, 0.3)
    thin_grid = qc.sampling_plan(thin)
    assert thin_grid["required_voxels"] == 321_048_000 and thin_grid["coverage"] == "screening"
    assert thin_grid["voxels"] <= 8_000_000
    assert qc.implicit_requirements(thin, stats)["required_points"] == 322_755_861
    assert qc.quality_check(thin, byte_limit=4096)["unresolved"] == ["qc_capacity"]
    assert qc.quality_check(thin, seconds=0.0)["unresolved"] == ["qc_timeout"]
    with pytest.raises(ValueError):
        qc.voxel_scan(p, [2**40] * 3)
    with pytest.raises((ValueError, OverflowError, RuntimeError)):
        qc.connectivity(np.zeros((3, 4, 5), dtype="u1"), frontier_bytes=100)
    stop = cancel_flag()
    stop.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        qc.quality_check(p, cancel=stop)


def test_e03_implicit_shape_gate():
    p = solve_phase((14,) * 3, 7, 0.6)
    q = dict(coverage="full_voxel", core="pass", export_allowed=True, wall=dict(clearance_lower_mm=0.6))
    size = qc.implicit_requirements(p, q)
    assert size["required_points"] == 357911 and size["required_counts"] == [71] * 3
    assert not qc.implicit_requirements(p, q, [100] * 3)["reasons_zh"]
    for shape in ([71, 70, 71], [100, 100, 101], [1_000_001, 2, 2]):
        assert qc.prepare_implicit(p, q, shape)[1] is None


def test_implicit_rejects_equal_distance_and_local_proof(monkeypatch):
    p = solve_phase([7] * 3, 7, 0.6)
    proof = qc._tube_bound(p)
    assert proof["certified"]
    grid = qc.ImplicitGrid(tuple(np.array([0.0, 7.0]) for _ in range(3)), np.zeros((2, 2, 2)))
    proof["tube"].update(method="local_h2", global_reach_lower_mm=0.3)
    assert qc._implicit_clearance(p, grid, {"wall": proof}, None, float("inf")) is None
    proof["tube"]["global_reach_lower_mm"] = 0.5
    monkeypatch.setattr(qc, "_implicit_tube_bound", lambda *_: dict(certified=True, reach_lower_mm=0.5))

    def equal_distance(self, xyz, **kwargs):
        z = np.zeros(len(xyz))
        return dict(F=z, d=z + (0.5 - 1e-12), residual=z, tangent=z, resolved=z == 0, q=z + 1)

    monkeypatch.setattr(type(p), "sample", equal_distance)
    assert qc._implicit_clearance(p, grid, {"wall": proof}, None, float("inf")) is None


@pytest.mark.parametrize("phase", list("ABS"))
@pytest.mark.parametrize("topology", ["Gyroid", "Diamond"])
@pytest.mark.parametrize("detail", ["low", "medium", "high"])
def test_m01_graded_closed_mesh(topology, phase, detail):
    centers = tuple(np.array(c) for c in ([1, 3.4, 6.0], [1.2, 6.0], [2.0, 4.3, 6.0]))
    k = np.indices((3, 2, 3))
    plan = from_cell_fields(
        (7.0,) * 3, centers, 7 + 0.04 * k[0] + 0.02 * k[2], 0.55 + 0.03 * k[1], topology=topology
    )
    kw = dict(
        topology=topology,
        domain_m=(0.007,) * 3,
        phase_plan=plan,
        phase=phase,
        L_mm=plan.L,
        t_mm=plan.t,
        detail=detail,
    )
    mesh = extract_lattice_mesh_native(**kw)
    reference = extract_lattice_mesh_vtk_reference(**kw)
    np.testing.assert_allclose(mesh.bounds_m, reference["bounds_m"], atol=2e-5)
    _, ids = np.unique(mesh.positions, axis=0, return_inverse=True)
    tri = ids[mesh.indices]
    edges = np.concatenate([tri[:, [i, (i + 1) % 3]] for i in range(3)])
    counts = np.unique(np.sort(edges, axis=1), axis=0, return_counts=True)[1]
    assert np.all(counts == 2)
    a, b, c = mesh.positions[mesh.indices].astype(float).transpose(1, 0, 2)
    assert (a * np.cross(b, c)).sum() > 0
    np.testing.assert_allclose(np.linalg.norm(mesh.normals, axis=1), 1.0, atol=0.001)
    area = 0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1).sum()
    assert area == pytest.approx(reference["area_m2"], rel=0.02)


def test_m01_graded_inputs_and_resource_caps():
    args = dict(
        topology="Gyroid",
        domain_m=(0.007,) * 3,
        centers_m=tuple(np.array([0.001, 0.006]) for _ in range(3)),
        L_mm=7 + 0.05 * np.indices((2, 2, 2))[0],
        t_mm=0.6,
    )
    mesh = extract_lattice_mesh_native(**args)
    assert mesh.phase_rule.startswith("normal_offset_v2")
    varied = dict(args, L_mm=7.0, t_mm=0.6 + 0.01 * np.indices((2, 2, 2))[2], wall_rule="normal_offset_v2")
    assert not np.array_equal(mesh.positions, extract_lattice_mesh_native(**varied).positions)
    for cap in (
        "max_raw_vertices",
        "max_raw_triangles",
        "max_vertices",
        "max_triangles",
        "max_sample_points",
    ):
        with pytest.raises(MeshLimitError):
            extract_lattice_mesh_native(**args, **{cap: 10})
    stop = cancel_flag()
    stop.cancel()
    with pytest.raises(RuntimeError, match="cancel"):
        extract_lattice_mesh_native(**args, cancel=stop)


def test_q03_screening_and_corrupt_jacobian():
    from dataclasses import replace

    plan = solve_phase([7] * 3, 7.0, 0.6)
    result = qc.quality_check(plan, voxel_limit=40000)
    assert result["coverage"] == "screening" and result["state"] == "warn"
    assert qc.implicit_requirements(plan, result, [97] * 3)["reasons_zh"]
    J = plan.J.copy()
    J[..., 2, 2] *= -1
    broken = qc.quality_check(replace(plan, J=J))
    assert broken["state"] == "fail" and not broken["export_allowed"]
    grid = qc.sampling_plan(solve_phase((1e11, 7, 7), 7.0, 0.6))
    assert grid["voxels"] <= 8_000_000 and grid["coverage"] == "screening"


@pytest.mark.parametrize("d", range(3))
@pytest.mark.parametrize("topology", ["Gyroid", "Diamond"])
def test_q01_shifted_slices_and_all_physical_faces(d, topology):
    plan = solve_phase([7.0] * 3, 7.0, 0.6, topology=topology, workers=2)
    shape = (31, 33, 35)
    shift = (0.375, 0.25, 0.75)
    ports = []
    for side in "AB":
        for face, role in zip(("min", "max"), ("inlet", "outlet")):
            ranges = [[0.11, 6.92] for _ in range(3)]
            ranges[d] = [float(7 * (face == "max"))] * 2
            ports.append(
                dict(
                    side=side,
                    role=role,
                    flow=np.eye(3)[d].tolist(),
                    face="xyz"[d] + "_" + face,
                    ranges_mm=ranges,
                )
            )
    stats, openings = qc.voxel_scan(plan, shape, ports=ports, block_width=7, scan_axis=d, shift=shift)
    for opening in openings:
        assert sum(opening[k] for k in ("own_mm2", "opposite_mm2", "solid_mm2")) == pytest.approx(6.81**2)
        assert 0 < opening["connected_mm2"] <= opening["own_mm2"] + 1e-12
    axes = [(np.arange(n) + x) * 7 / n for n, x in zip(shape, shift)]
    xyz = np.stack(np.meshgrid(*axes, indexing="ij"), axis=-1)
    s = plan.sample(xyz.reshape(-1, 3))
    for phase, mask in (("A", s["f_lo"] < 0), ("B", s["f_hi"] > 0), ("S", s["F"] <= 0), ("void", s["F"] > 0)):
        for adjacency, rank in (("6", 1), ("26", 3)):
            _, components = ndimage.label(mask.reshape(shape), ndimage.generate_binary_structure(3, rank))
            info = stats[adjacency][phase]
            assert (info["count"], info["voxels"]) == (components, mask.sum())


def test_q02_injected_blocked_ports_and_cut_channels():
    x, y, z = np.indices((15, 16, 17))
    solid = (x >= 6) & (x <= 8)
    area = np.zeros((*x.shape, 4))
    for side in range(2):
        for face in range(2):
            area[2 + side * 10, 15 * face, 8, 2 * side + face] = 1
    assert qc.inspect_mask(solid, x - 7.0, port_area=area)["state"] == "pass"
    for side in range(2):
        channel = x < 6 if not side else x > 8
        for stop in (7, 15):
            damaged = solid | (channel & (y == stop))
            verdict = qc.inspect_mask(damaged, x - 7.0, port_area=area)
            assert verdict["state"] == "fail"
            assert any(code.startswith("port_blocked_") for code in verdict["failures"])


@pytest.mark.parametrize("delta", (0.12, -0.12))
@pytest.mark.parametrize("n", (5, 9, 17))
def test_s3_01_process_limit_rejects_below_clearance_lower_bound(delta, n):
    from tm1.physical_models.continuous_field import from_decision_vector
    from tm1.physical_models.tpms_phase import from_control_field

    fc = from_decision_vector(
        [7.0] * 5 + [0.6, 0.3, 0.6, 0.3, 0.6],
        "Gyroid",
        16.0,
        0.007,
        0.007,
        5,
        1,
        n_ctrl_z=1,
        Lz_domain=0.007,
        symmetric_y=False,
        spline_order=1,
        L_bounds=(4.0, 8.0),
        t_bounds=(0.3, 0.6),
    )
    plan = from_control_field(fc, (n, n, n), delta=delta)
    blocked = qc.quality_check(plan, min_wall_mm=0.31)
    assert not blocked["export_allowed"]
    assert blocked["wall"]["state"] in ("fail", "unresolved")
    assert blocked["wall"]["min_normal_mm"] < 0.305
    assert blocked["wall"]["clearance_lower_mm"] == pytest.approx(0.3, abs=1e-12)
    allowed = qc.quality_check(plan, min_wall_mm=0.30)
    assert allowed["export_allowed"]
    assert allowed["wall"]["state"] in ("pass", "warn")


@pytest.mark.parametrize("delta", (0.55, -0.55, 0.12))
def test_s3_03_far_field_saturated_seeds_are_rejected(delta):
    from tm1.physical_models.continuous_field import from_decision_vector
    from tm1.physical_models.tpms_phase import from_control_field

    fc = from_decision_vector(
        [7.0] * 27 + [0.31] * 13 + [0.30] + [0.31] * 13,
        "Gyroid",
        16.0,
        0.007,
        0.007,
        3,
        3,
        n_ctrl_z=3,
        Lz_domain=0.007,
        symmetric_y=False,
        spline_order=1,
        L_bounds=(4.0, 8.0),
        t_bounds=(0.3, 0.6),
    )
    plan = from_control_field(fc, (9, 9, 9), delta=delta)
    pts, _, _, _ = qc._middle_points(plan, None, float("inf"))
    sampled = plan.sample(pts, walls=False)
    mag = np.linalg.norm(sampled["g"], axis=1)
    assert float(np.max(np.abs(sampled["q"]) / np.maximum(mag, plan.eps_g))) <= 1e-4 * plan.t_min
    verdict = qc.quality_check(plan)
    assert verdict["wall"]["missing"] == 0
    assert verdict["wall"]["state"] != "fail"
    assert verdict["export_allowed"]


def test_offline_voxel_cap_explicit_opt_in_and_default_guard():
    # 120 x 56 x 48 mm with t=0.45 mm -> step=0.15 mm -> 800 x 374 x 320 = 95,744,000 voxels (>64M, <=512M).
    plan = solve_phase((120.0, 56.0, 48.0), 6.0, 0.45, topology="Gyroid", workers=2)
    default_grid = qc.sampling_plan(plan)
    assert default_grid["required_voxels"] == 95_744_000
    assert default_grid["coverage"] == "screening"
    assert default_grid["voxels"] <= qc.MAX_EXTRA

    with pytest.raises(ValueError, match="invalid QC capacity"):
        qc.sampling_plan(plan, voxel_limit=100_000_000)
    with pytest.raises(ValueError, match="invalid QC capacity"):
        qc.sampling_plan(plan, voxel_limit=qc.OFFLINE_MAX_VOXELS + 1, offline=True)
    with pytest.raises(ValueError, match="invalid QC capacity"):
        qc.sampling_plan(plan, offline="yes")  # type: ignore[arg-type]

    offline_grid = qc.sampling_plan(plan, offline=True)
    assert offline_grid["coverage"] == "full_voxel"
    assert offline_grid["voxels"] == 95_744_000
    assert offline_grid["counts"] == [800, 374, 320]

    # Native Connectivity enforces 64M by default and allows streaming push/finish above 64M up to 512M.
    from tm1.physical_models._native_gateway import _native_geometry

    conn_cls = _native_geometry.phase_module().Connectivity
    with pytest.raises((ValueError, MemoryError, OverflowError, RuntimeError)):
        conn_cls((401, 400, 400), (0, 1, 2), 1024 * 1024)
    offline_conn = conn_cls((401, 400, 400), (0, 1, 2), qc.FRONT_BYTES, qc.OFFLINE_MAX_VOXELS)
    plane_zero = np.zeros((400, 400), dtype=np.uint8)
    empty_area = np.empty(0, dtype=np.float64)
    for _ in range(400):
        offline_conn.push(plane_zero, empty_area)
    plane_last = plane_zero.copy()
    plane_last[-1, -1] = 1
    offline_conn.push(plane_last, empty_area)
    stats_64m = qc._unpack(offline_conn, (401, 400, 400), (401.0, 400.0, 400.0))
    assert stats_64m["6"]["A"]["voxels"] == 64_159_999
    assert stats_64m["6"]["B"]["main"]["first"] == 64_159_999
    assert stats_64m["6"]["void"]["voxels"] == 64_160_000
    assert stats_64m["6"]["void"]["mixed_roots"] == 1
    with pytest.raises(ValueError):
        conn_cls((2, 2, 2), (0, 1, 2), 1024 * 1024, qc.OFFLINE_MAX_VOXELS + 1)

    # Conservative 32-example cap: 1x1x67 alternating A/B has 33 A boundary fragments (>31 stored).
    alt = (np.arange(67, dtype=np.uint8) % 2).reshape(1, 1, 67)
    alt_stats = qc.connectivity(alt)
    assert alt_stats["6"]["A"]["count"] == 34
    assert len(alt_stats["6"]["A"]["fragments"]) == 31
    assert qc._refine_fragments(plan, alt_stats, (1, 1, 67), qc.MAX_EXTRA, None, float("inf")) == (0, False)

    # Explicit offline voxel_limit < required still falls back to screening; negative timeout rejected.
    assert qc.sampling_plan(plan, voxel_limit=80_000_000, offline=True)["coverage"] == "screening"
    with pytest.raises(ValueError, match="invalid QC timeout"):
        qc.quality_check(plan, seconds=-1.0)
