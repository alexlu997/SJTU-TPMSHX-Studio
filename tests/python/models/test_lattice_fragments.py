"""Check integer ownership, scale vetoes and deterministic fragment records."""

from copy import deepcopy
import math

import numpy as np
import pytest

from tm1.physical_models.tpms_phase import solve_phase
from tm1.postprocess import lattice_fragments as fragments, lattice_qc as qc


@pytest.mark.parametrize("variant", range(7))
@pytest.mark.parametrize("axis", range(3))
@pytest.mark.parametrize("mirror", [False, True])
def test_adversarial_masks(variant, axis, mirror):
    x = np.indices((13,) * 3)[0]
    solid = x == 6
    if variant == 0:
        solid[1, 6, 6] = True
    elif variant == 1:
        solid[4:7, 0:3, 5:8] = True
        solid[5, 1, 6] = False
    elif variant <= 4:
        solid[(6, *[(6, 6), (0, 6), (0, 0)][variant - 2])] = False
    elif variant == 5:
        solid[6, 1, 1] = False
        solid[5, 1, 1] = True
    else:
        solid[6, 0, 0] = False
        solid[5, 0, 0] = solid[5, 1, 0] = solid[5, 0, 1] = True
    q = np.where(x < 6, -1.0, 1.0)
    if mirror:
        solid, q = solid[::-1], q[::-1]
    permutation = np.roll(np.arange(3), axis)
    result = qc.inspect_mask(solid.transpose(permutation), q.transpose(permutation))
    if variant == 6:
        assert "diagonal_cross_flow" in result["unresolved"]
    else:
        assert result["state"] == "fail"


def test_solid_parent_hole_does_not_match_child_by_bbox():
    parent = np.ones((3, 3, 3), dtype=bool)
    parent[1, 1, 1] = False
    fine = np.zeros((12, 12, 12), dtype=np.int32)
    fine[4:8, 4:8, 4:8] = 1
    fine[1, 1, 1] = 2
    fine[-2, -1, -2] = 3
    assert fragments._children(fine, parent) == [2, 3]
    assert fragments._faces(
        np.zeros(3), np.ones(3), np.zeros(3), np.ones(3), [1, 2, 3]
    ) == (23, 40)


def test_fragment_capacity_and_identity_are_fail_closed():
    p = solve_phase([7] * 3, 7.0, 0.6)
    shape = qc.sampling_plan(p)["counts"]
    stats, _ = qc.voxel_scan(p, shape)
    assert fragments._complete(stats)
    for capacity, limit in [(8, 1 << 20), (qc.MAX_EXTRA, 1)]:
        assert qc._refine_fragments(
            p, stats, shape, capacity, None, math.inf, tile_limit=limit
        ) == (0, False)
    for key in ("first", "voxels", "seed_mask"):
        bad = deepcopy(stats)
        bad["6"]["S"]["fragments"][0][key] += 1
        assert qc._refine_fragments(p, bad, shape, qc.MAX_EXTRA, None, math.inf) == (
            0,
            False,
        )


def test_original_failures_survive_a_later_rescan(monkeypatch):
    plan = solve_phase([7] * 3, 7.0, 0.6)
    original = qc.voxel_scan
    calls = []

    def scan(*args, **kwargs):
        stats, openings = original(*args, **kwargs)
        if not calls:
            stats["6"]["S"]["internal"] += 1
            stats["6"]["void"]["mixed_roots"] += 1
            stats["26"]["S"]["count"] += 1
        calls.append(None)
        return stats, openings

    monkeypatch.setattr(qc, "voxel_scan", scan)
    result = qc.quality_check(plan)
    assert len(calls) == 2 and {"cross_flow", "S_island"} <= set(result["failures"])
    assert not result["export_allowed"]


def test_true_faces_and_cut_evidence():
    p = solve_phase([7] * 3, 7, 0.6)
    verdict = qc.quality_check(p)
    records = verdict["fragment_audit"]["records"]
    assert len(records) == 2 and verdict["export_allowed"]
    for record in records:
        assert record["outcome"] == "clipped"
        assert record["face_witness"][0]["radius_lower_mm"] > 0
        assert not record["attempts"][-1]["escape_mask"]
        assert record["cover_digest"] == verdict["continuous_topology"]["cover_digest"]


@pytest.mark.parametrize("defect", ["diagonal", "island", "disappeared", "mixed"])
def test_fine_grid_vetoes_a_valid_coarse_component(defect, monkeypatch):
    p = solve_phase([7] * 3, 7, 0.6)
    original = fragments._sample

    def damaged(plan, h, start, end, scale, cancel, deadline):
        if scale != 4:
            return original(plan, h, start, end, scale, cancel, deadline)
        cells = np.zeros(tuple((end - start) * scale), dtype=np.uint8)
        if defect == "diagonal":
            cells.fill(2)
            cells[0, 0, 0], cells[1, 1, 0] = 0, 1
        if defect == "island":
            # Both children occupy the first parent. Only one touches the box.
            cells[0, 0, 0] = cells[3, 3, 3] = 2
        if defect == "mixed":
            cells[-1, -1, -1] = 1
        return cells

    monkeypatch.setattr(fragments, "_sample", damaged)
    result = qc.quality_check(p)
    assert not result["export_allowed"]
    if defect == "island":
        assert "S_island" in result["failures"]
    elif defect == "mixed":
        assert "cross_flow" in result["failures"]
    else:
        assert "boundary_fragment_extent" in result["unresolved"]
        if defect == "diagonal":
            calls = result["fragment_audit"]["records"][0]["attempts"]
            assert any(r["mixed26"] and not r["mixed6"] for r in calls)
