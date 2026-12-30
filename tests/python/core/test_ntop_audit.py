"""Unit tests for independent Route 2 STL, shelled partition, voxelized STL, and probe audits."""
from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest

from engineering.scripts.ntop_audit import (
    audit_shelled_field,
    audit_shelled_stl,
    compute_port_boxes,
    inspect_binary_stl,
    inspect_partition,
    verify_probe_csv,
)
from tm1.physical_models.tpms_phase import solve_phase


def _cube_triangles(
    lo: tuple[float, float, float],
    hi: tuple[float, float, float],
    *,
    inward: bool = False,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]:
    x0, y0, z0 = lo
    x1, y1, z1 = hi
    v = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    quads = [
        (0, 3, 2, 1),  # z0 (-z)
        (4, 5, 6, 7),  # z1 (+z)
        (0, 1, 5, 4),  # y0 (-y)
        (2, 3, 7, 6),  # y1 (+y)
        (0, 4, 7, 3),  # x0 (-x)
        (1, 2, 6, 5),  # x1 (+x)
    ]
    tris = []
    for a, b, c, d in quads:
        if inward:
            tris.append((v[a], v[c], v[b]))
            tris.append((v[a], v[d], v[c]))
        else:
            tris.append((v[a], v[b], v[c]))
            tris.append((v[a], v[c], v[d]))
    return tris


def _write_binary_stl(
    path: Path,
    tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]],
) -> Path:
    buf = bytearray(80)
    buf += struct.pack('<I', len(tris))
    for p0, p1, p2 in tris:
        buf += struct.pack('<3f3f3f3fH', 0.0, 0.0, 0.0, *p0, *p1, *p2, 0)
    path.write_bytes(bytes(buf))
    return path


def _voxel_grid_to_stl(
    metal: np.ndarray,
    origin: tuple[float, float, float],
    step: float,
    path: Path,
) -> Path:
    """Emit an exact outward-oriented watertight binary STL of every exposed metal voxel face."""
    nx, ny, nz = metal.shape
    ox, oy, oz = origin
    tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] = []
    padded = np.pad(metal, 1, mode='constant', constant_values=False)

    # 6 neighbor directions and their outward CCW quad corners in unit-voxel coordinates.
    face_specs = [
        ((-1, 0, 0), ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0))),
        ((1, 0, 0), ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1))),
        ((0, -1, 0), ((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1))),
        ((0, 1, 0), ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0))),
        ((0, 0, -1), ((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0))),
        ((0, 0, 1), ((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1))),
    ]
    for (di, dj, dk), corners in face_specs:
        nbr = padded[1 + di : 1 + di + nx, 1 + dj : 1 + dj + ny, 1 + dk : 1 + dk + nz]
        exposed = metal & (~nbr)
        ii, jj, kk = np.nonzero(exposed)
        for i, j, k in zip(ii.tolist(), jj.tolist(), kk.tolist(), strict=True):
            pts = [(ox + (i + c[0]) * step, oy + (j + c[1]) * step, oz + (k + c[2]) * step) for c in corners]
            tris.append((pts[0], pts[1], pts[2]))
            tris.append((pts[0], pts[2], pts[3]))
    return _write_binary_stl(path, tris)


def test_inspect_binary_stl_watertight_shells_pinch_and_self_intersection(tmp_path: Path):
    cube_tris = _cube_triangles((0.0, 0.0, 0.0), (2.0, 3.0, 4.0))
    p0, p1, p2 = cube_tris[0]
    cube_tris[0] = ((-0.0 if p0[0] == 0.0 else p0[0], p0[1], p0[2]), p1, p2)
    clean_path = _write_binary_stl(tmp_path / 'clean.stl', cube_tris)
    rep = inspect_binary_stl(clean_path)
    assert rep['watertight_manifold'] is True
    assert rep['single_closed_shell'] is True
    assert rep['shell_count'] == 1
    assert rep['non_manifold_vertices'] == 0
    assert rep['self_intersection_checked'] is True
    assert rep['self_intersections'] == 0
    assert rep['signed_volume_mm3'] == pytest.approx(24.0, rel=1e-6)
    assert rep['surface_area_mm2'] == pytest.approx(52.0, rel=1e-6)

    # A03 counterexample 1: two positive tetrahedra touching only at origin O (8 faces, 7 verts).
    v = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]
    f = [(0, 2, 1), (0, 1, 3), (0, 3, 2), (1, 2, 3)]
    pinch_tris = [(v[a], v[b], v[c]) for a, b, c in f] + [
        (tuple(-x for x in v[c]), tuple(-x for x in v[b]), tuple(-x for x in v[a])) for a, b, c in f
    ]
    rep_pinch = inspect_binary_stl(_write_binary_stl(tmp_path / 'pinch.stl', pinch_tris))
    assert rep_pinch['shell_count'] == 2
    assert rep_pinch['non_manifold_vertices'] == 1
    assert rep_pinch['watertight_manifold'] is False
    assert rep_pinch['single_closed_shell'] is False

    # A03 counterexample 2: self-intersecting unit cube with (1,1,1) moved to (-0.25, 0.4, 0.6).
    unit_tris = _cube_triangles((0.0, 0.0, 0.0), (1.0, 1.0, 1.0))
    moved = (-0.25, 0.4, 0.6)
    si_tris = [tuple(moved if pt == (1.0, 1.0, 1.0) else pt for pt in tri) for tri in unit_tris]
    rep_si = inspect_binary_stl(_write_binary_stl(tmp_path / 'self_intersect.stl', si_tris))
    assert rep_si['self_intersection_checked'] is True
    assert rep_si['self_intersections'] > 0
    assert rep_si['watertight_manifold'] is False
    assert rep_si['single_closed_shell'] is False

    # Floating metal island (2 positive shells) -> watertight=True, single_closed_shell=False.
    island_tris = cube_tris + _cube_triangles((10.0, 0.0, 0.0), (11.0, 1.0, 1.0))
    rep_island = inspect_binary_stl(_write_binary_stl(tmp_path / 'island.stl', island_tris))
    assert rep_island['watertight_manifold'] is True
    assert rep_island['single_closed_shell'] is False
    assert rep_island['shell_count'] == 2
    assert rep_island['positive_volume_shells'] == 2

    # Trapped internal powder pocket (1 positive + 1 negative shell).
    pocket_tris = cube_tris + _cube_triangles((0.5, 0.5, 0.5), (1.5, 1.5, 1.5), inward=True)
    rep_pocket = inspect_binary_stl(_write_binary_stl(tmp_path / 'pocket.stl', pocket_tris))
    assert rep_pocket['single_closed_shell'] is False
    assert rep_pocket['negative_volume_shells'] == 1

    # Open edge, flipped winding, duplicate face, ASCII STL rejected.
    assert inspect_binary_stl(_write_binary_stl(tmp_path / 'open.stl', cube_tris[:-1]))['open_edges'] == 3
    flipped = list(cube_tris)
    a, b, c = flipped[0]
    flipped[0] = (a, c, b)
    assert inspect_binary_stl(_write_binary_stl(tmp_path / 'flip.stl', flipped))['orientation_conflicts'] > 0
    assert inspect_binary_stl(_write_binary_stl(tmp_path / 'dup.stl', cube_tris + [cube_tris[0]]))['duplicate_faces'] == 1
    ascii_stl = tmp_path / 'ascii.stl'
    ascii_stl.write_text('solid a\nendsolid a\n' * 10, encoding='utf-8')
    with pytest.raises(ValueError, match='ASCII STL is not supported'):
        inspect_binary_stl(ascii_stl)


def _make_clean_partition_volume():
    metal = np.ones((13, 11, 11), dtype=bool)
    metal[:, 2:4, 4:7] = False
    metal[4:9, 7:9, :] = False

    pt0 = np.zeros_like(metal)
    pt0[0, 2:4, 4:7] = True
    pt1 = np.zeros_like(metal)
    pt1[-1, 2:4, 4:7] = True
    pt2 = np.zeros_like(metal)
    pt2[4:9, 7:9, 0] = True
    pt3 = np.zeros_like(metal)
    pt3[4:9, 7:9, -1] = True

    wrong = np.zeros_like(metal)
    seed_a = np.zeros_like(metal)
    seed_a[6, 2:4, 5] = True
    seed_b = np.zeros_like(metal)
    seed_b[6, 7:9, 5] = True
    return metal, (pt0, pt1, pt2, pt3), wrong, seed_a, seed_b


def test_inspect_partition_clean_faults_a05_unauth_hole_and_a10_duplicate_port():
    metal, pts, wrong, seed_a, seed_b = _make_clean_partition_volume()
    ok = inspect_partition(metal, pts, wrong, seed_a, seed_b)
    assert ok['passed'] is True
    assert ok['connectivity']['6']['cavity_masks'] == [3, 12]
    assert ok['connectivity']['26']['cavity_masks'] == [3, 12]

    # Fault 1: blocked port (seal A outlet).
    m1 = metal.copy()
    m1[-1, :, :] = True
    r1 = inspect_partition(m1, (pts[0], np.zeros_like(metal), pts[2], pts[3]), wrong, seed_a, seed_b)
    assert r1['passed'] is False

    # A10 counterexample: sealing Ao and passing duplicate (pt0, pt0, pt2, pt3) must FAIL!
    r_dup_port = inspect_partition(m1, (pts[0], pts[0], pts[2], pts[3]), wrong, seed_a, seed_b)
    assert r_dup_port['passed'] is False
    assert any('port_0_overlaps_port_1' in msg for msg in r_dup_port['reasons'])

    # Fault 2: cross-flow hole.
    m2 = metal.copy()
    m2[6, 4:7, 5] = False
    r2 = inspect_partition(m2, pts, wrong, seed_a, seed_b)
    assert r2['passed'] is False
    assert r2['connectivity']['6']['cavity_masks'] == [15]

    # Fault 3: closed dead powder pocket.
    m3 = metal.copy()
    m3[2, 9, 2] = False
    r3 = inspect_partition(m3, pts, wrong, seed_a, seed_b)
    assert r3['passed'] is False
    assert 0 in r3['connectivity']['6']['cavity_masks']

    # Fault 4: floating metal island.
    m4 = metal.copy()
    m4[3:10, 1:5, 3:8] = False
    m4[6, 3, 5] = True
    sa4 = np.zeros_like(metal)
    sa4[2, 2, 5] = True
    r4 = inspect_partition(m4, pts, wrong, sa4, seed_b)
    assert r4['passed'] is False
    assert r4['connectivity']['6']['metal_components'] == 2

    # Fault 5: 26-only diagonal cross-flow leak.
    m5 = np.ones((7, 7, 7), dtype=bool)
    m5[0:3, 0:3, 0:3] = False
    m5[3:7, 3:7, 3:7] = False
    p5 = tuple(np.zeros_like(m5) for _ in range(4))
    p5[0][0, 1, 1] = True
    p5[1][1, 0, 1] = True
    p5[2][6, 5, 5] = True
    p5[3][5, 5, 6] = True
    sa5, sb5 = np.zeros_like(m5), np.zeros_like(m5)
    sa5[1, 1, 1] = True
    sb5[5, 5, 5] = True
    r5 = inspect_partition(m5, p5, np.zeros_like(m5), sa5, sb5)
    assert r5['passed'] is False
    assert r5['connectivity']['26']['cavity_masks'] == [15]

    # A05 counterexample: punching unauthorized hole to y_min with empty wrong_boundary MUST FAIL!
    m_hole = metal.copy()
    m_hole[6, 0:2, 5] = False
    r_hole = inspect_partition(m_hole, pts, wrong, seed_a, seed_b)
    assert r_hole['passed'] is False
    assert r_hole['wrong_boundary_cells'] > 0


def test_audit_shelled_stl_end_to_end_clean_solid_cube_wrong_ports_and_crossflow(tmp_path: Path):
    # Construct a 10x10x10 mm core inside a 1.5 mm shell (OuterBox [-1.5, 11.5]^3, 13x13x13 voxels at 1 mm).
    # Channel A runs along x (y in [1.5, 3.5], z in [3.5, 6.5]) -> open at x_min and x_max.
    # Channel B runs along y (x in [3.5, 6.5], z in [7.5, 9.5]) -> open at y_min and y_max.
    metal = np.ones((13, 13, 13), dtype=bool)
    metal[:, 3:5, 5:8] = False       # A: y in [1.5, 3.5], z in [3.5, 6.5]
    metal[5:8, :, 9:11] = False      # B: x in [3.5, 6.5], z in [7.5, 9.5]
    dom = [10.0, 10.0, 10.0]
    ports_cross = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[10.0, 10.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [0.0, 0.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [10.0, 10.0], [0.0, 10.0]]},
    ]
    seed_a_pts = np.array([[5.0, 2.5, 5.0]])
    seed_b_pts = np.array([[5.0, 5.0, 8.5]])

    clean_stl = _voxel_grid_to_stl(metal, (-1.5, -1.5, -1.5), 1.0, tmp_path / 'shelled_clean.stl')
    res_ok = audit_shelled_stl(
        clean_stl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.5,
        seed_a_pts_mm=seed_a_pts, seed_b_pts_mm=seed_b_pts,
    )
    assert res_ok['passed'] is True
    assert res_ok['stl']['single_closed_shell'] is True
    assert res_ok['partition']['connectivity']['6']['cavity_masks'] == [3, 12]
    assert res_ok['partition']['connectivity']['26']['cavity_masks'] == [3, 12]

    # A02 counterexample 1: solid cube passes single_closed_shell, MUST FAIL audit_shelled_stl!
    solid_stl = _write_binary_stl(tmp_path / 'solid_cube.stl', _cube_triangles((-1.5, -1.5, -1.5), (11.5, 11.5, 11.5)))
    res_solid = audit_shelled_stl(
        solid_stl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.5,
        seed_a_pts_mm=seed_a_pts, seed_b_pts_mm=seed_b_pts,
    )
    assert res_solid['stl']['single_closed_shell'] is True
    assert res_solid['passed'] is False

    # A02 counterexample 2: cross-flow STL audited against split-window ports MUST FAIL!
    ports_split = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [1.0, 4.0], [1.0, 9.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[10.0, 10.0], [1.0, 4.0], [1.0, 9.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'x_max', 'flow': [-1, 0, 0], 'ranges_mm': [[10.0, 10.0], [6.0, 9.0], [1.0, 9.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'x_min', 'flow': [-1, 0, 0], 'ranges_mm': [[0.0, 0.0], [6.0, 9.0], [1.0, 9.0]]},
    ]
    res_mismatch = audit_shelled_stl(
        clean_stl, domain_mm=dom, ports=ports_split, t_shell_mm=1.5, step_mm=0.5,
        seed_a_pts_mm=seed_a_pts, seed_b_pts_mm=seed_b_pts,
    )
    assert res_mismatch['passed'] is False
    assert res_mismatch['partition']['wrong_boundary_cells'] > 0

    # A02 counterexample 3: cross-flow hole inside STL MUST FAIL!
    m_leak = metal.copy()
    m_leak[6, 4, 7:10] = False
    leak_stl = _voxel_grid_to_stl(m_leak, (-1.5, -1.5, -1.5), 1.0, tmp_path / 'shelled_leak.stl')
    res_leak = audit_shelled_stl(
        leak_stl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.5,
        seed_a_pts_mm=seed_a_pts, seed_b_pts_mm=seed_b_pts,
    )
    assert res_leak['passed'] is False
    assert res_leak['partition']['connectivity']['6']['cavity_masks'] == [15]


def test_audit_shelled_field_real_gyroid_a05_unresolved_and_a10_port_checks():
    dom = [14.0, 14.0, 14.0]
    plan = solve_phase(dom, 7.0, 0.5, topology='Gyroid', workers=2)
    ports = [
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 14.0], [14.0, 14.0], [0.0, 14.0]]},
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 14.0], [0.0, 14.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 14.0], [0.0, 0.0], [0.0, 14.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[14.0, 14.0], [0.0, 14.0], [0.0, 14.0]]},
    ]
    rep = audit_shelled_field(plan, ports, t_shell_mm=1.5)
    assert rep['passed'] is True
    assert rep['bad_sample_count'] == 0
    assert rep['closure_error_rel'] < 1e-12
    assert rep['partition']['connectivity']['6']['cavity_masks'] == [3, 12]

    # A05 counterexamples: unresolved=False and single q=NaN sample MUST FAIL!
    class _UnresolvedProxy:
        domain_mm = plan.domain_mm
        t_min = plan.t_min
        L_min = plan.L_min

        def sample(self, pts):
            out = dict(plan.sample(pts))
            out['resolved'] = np.zeros_like(out['resolved'], dtype=bool)
            return out

    rep_unres = audit_shelled_field(_UnresolvedProxy(), ports, t_shell_mm=1.5, step_mm=0.5)
    assert rep_unres['passed'] is False
    assert rep_unres['bad_sample_count'] > 0

    class _NanSliceProxy:
        domain_mm = plan.domain_mm
        t_min = plan.t_min
        L_min = plan.L_min
        fired = False

        def sample(self, pts):
            out = dict(plan.sample(pts))
            if not self.fired:
                q = out['q'].copy()
                q[0] = np.nan
                out['q'] = q
                self.fired = True
            return out

    rep_nan = audit_shelled_field(_NanSliceProxy(), ports, t_shell_mm=1.5, step_mm=0.5)
    assert rep_nan['passed'] is False
    assert rep_nan['bad_sample_count'] >= 1

    # A10 / A07: same-side same-face overlap and NaN normal coords rejected.
    same_side = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0, 0], [1, 6], [1, 13]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_min', 'flow': [-1, 0, 0], 'ranges_mm': [[0, 0], [1, 6], [1, 13]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0, 14], [0, 0], [0, 14]]},
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0, 14], [14, 14], [0, 14]]},
    ]
    with pytest.raises(ValueError, match='overlap or touch'):
        compute_port_boxes(same_side, dom, t_shell_mm=1.5, eta_mm=0.1)


def test_verify_probe_csv_strict_a04_counterexamples(tmp_path: Path):
    expected = [
        {
            'xyz_mm': [1.0, 2.0, 3.0],
            'P': [1.0, 2.0, 3.0],
            'J': [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
            'T': 0.5,
            'F': -0.25,
        }
    ]
    header = 'x_mm,y_mm,z_mm,Px,Py,Pz,Jxx,Jxy,Jxz,Jyx,Jyy,Jyz,Jzx,Jzy,Jzz,Fsolid\n'

    ok_csv = tmp_path / 'ok.csv'
    ok_csv.write_text(header + '1,2,3,1.001,2.0,3.0,1.001,0,0,0,1,0,0,0,1,-0.251\n', encoding='utf-8')
    res_ok = verify_probe_csv(expected, ok_csv, L_ref_mm=6.283185307179586, t_min_mm=0.5)
    assert res_ok['passed'] is True
    assert res_ok['projection_diagnostics_checked'] is False

    # Strict < 0.01 rad: exact 0.01 must FAIL!
    eq_p_csv = tmp_path / 'eq_p.csv'
    eq_p_csv.write_text(header + '1,2,3,1.01,2.0,3.0,1.0,0,0,0,1,0,0,0,1,-0.25\n', encoding='utf-8')
    assert verify_probe_csv(expected, eq_p_csv, L_ref_mm=6.283185307179586, t_min_mm=0.5)['passed'] is False

    # Missing x_mm column must raise ValueError!
    no_x = tmp_path / 'no_x.csv'
    no_x.write_text('y_mm,z_mm,Px,Py,Pz,Jxx,Jxy,Jxz,Jyx,Jyy,Jyz,Jzx,Jzy,Jzz,Fsolid\n42,3,1,2,3,1,0,0,0,1,0,0,0,1,-0.25\n', encoding='utf-8')
    with pytest.raises(ValueError, match='missing mandatory probe columns'):
        verify_probe_csv(expected, no_x, L_ref_mm=6.283185307179586, t_min_mm=0.5)

    # regular=NaN, regular=inf, negative residual/tangent must ALL FAIL!
    diag_hdr = header.rstrip('\n') + ',residual,tangent,regular\n'
    for bad_name, suffix in (
        ('reg_nan', '0,0,nan'),
        ('reg_inf', '0,0,inf'),
        ('reg_zero', '0,0,0'),
        ('neg_res', '-100,0,1'),
        ('neg_tan', '0,-100,1'),
    ):
        p = tmp_path / f'{bad_name}.csv'
        p.write_text(diag_hdr + f'1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,-0.25,{suffix}\n', encoding='utf-8')
        res = verify_probe_csv(expected, p, L_ref_mm=6.283185307179586, t_min_mm=0.5)
        assert res['passed'] is False
        assert res['projection_diagnostics_checked'] is True

    # Valid diagnostics pass with projection_diagnostics_checked=True.
    diag_ok = tmp_path / 'diag_ok.csv'
    diag_ok.write_text(diag_hdr + '1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,-0.25,1e-6,1e-5,1\n', encoding='utf-8')
    res_dok = verify_probe_csv(expected, diag_ok, L_ref_mm=6.283185307179586, t_min_mm=0.5)
    assert res_dok['passed'] is True
    assert res_dok['projection_diagnostics_checked'] is True

    # NaN reference F or empty expected_probes must raise ValueError!
    bad_ref = [dict(expected[0], F=float('nan'))]
    with pytest.raises(ValueError, match='non-finite'):
        verify_probe_csv(bad_ref, ok_csv, L_ref_mm=6.283185307179586, t_min_mm=0.5)
    with pytest.raises(ValueError, match='non-empty'):
        verify_probe_csv([], ok_csv, L_ref_mm=6.283185307179586, t_min_mm=0.5)

    # P2 #2: Unknown typo column (regluar=0) or partial diagnostics must raise ValueError!
    typo_csv = tmp_path / 'typo.csv'
    typo_csv.write_text(header.rstrip('\n') + ',regluar\n1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,-0.25,0\n', encoding='utf-8')
    with pytest.raises(ValueError, match='unknown probe columns'):
        verify_probe_csv(expected, typo_csv, L_ref_mm=6.283185307179586, t_min_mm=0.5)

    partial_csv = tmp_path / 'partial.csv'
    partial_csv.write_text(header.rstrip('\n') + ',residual\n1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,-0.25,0\n', encoding='utf-8')
    with pytest.raises(ValueError, match='partial projection diagnostics'):
        verify_probe_csv(expected, partial_csv, L_ref_mm=6.283185307179586, t_min_mm=0.5)

    # P2 #1: Far-field point (F > 0.05*T) with large finite residual and regular=1 MUST PASS,
    # while near-wall point (F <= 0.05*T) exceeding 1e-4*t_min MUST FAIL!
    far_exp = [dict(expected[0], F=0.2259, T=0.45)]
    far_csv = tmp_path / 'far_diag.csv'
    far_csv.write_text(diag_hdr + '1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,0.2259,0.529,0.12,1\n', encoding='utf-8')
    res_far = verify_probe_csv(far_exp, far_csv, L_ref_mm=6.283185307179586, t_min_mm=0.35)
    assert res_far['passed'] is True
    assert res_far['projection_diagnostics_checked'] is True

    near_bad = tmp_path / 'near_bad.csv'
    near_bad.write_text(diag_hdr + '1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,-0.25,0.01,0,1\n', encoding='utf-8')
    res_near_bad = verify_probe_csv(expected, near_bad, L_ref_mm=6.283185307179586, t_min_mm=0.5)
    assert res_near_bad['passed'] is False

    # P2 #2: Foot-only columns with NaN / negative T_foot MUST fail even without diag columns;
    # contradictory d_mm cannot cancel near-wall check!
    foot_only_hdr = header.rstrip('\n') + ',d_mm,T_foot_mm\n'
    foot_nan = tmp_path / 'foot_nan.csv'
    foot_nan.write_text(foot_only_hdr + '1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,-0.25,nan,-1\n', encoding='utf-8')
    assert verify_probe_csv(expected, foot_nan, L_ref_mm=6.283185307179586, t_min_mm=0.5)['passed'] is False

    foot_diag_hdr = diag_hdr.rstrip('\n') + ',d_mm,T_foot_mm\n'
    bnd_exp = [dict(expected[0], F=0.021, T=0.4)]
    foot_lie = tmp_path / 'foot_lie.csv'
    foot_lie.write_text(foot_diag_hdr + '1,2,3,1,2,3,1,0,0,0,1,0,0,0,1,0.019,0.1,0,1,0.45,0.4\n', encoding='utf-8')
    assert verify_probe_csv(bnd_exp, foot_lie, L_ref_mm=6.283185307179586, t_min_mm=0.4)['passed'] is False


def _remap_stl_x(src_stl: Path, dst_stl: Path, x_lo_new: float, x_hi_new: float) -> Path:
    """Strictly order-preserving piecewise-linear x-remap mapping [4.5, 5.5] -> [x_lo_new, x_hi_new]."""
    raw = bytearray(src_stl.read_bytes())
    tri_count = struct.unpack_from('<I', raw, 80)[0]
    dtype = np.dtype([('normal', '<f4', (3,)), ('verts', '<f4', (3, 3)), ('attr', '<u2')])
    arr = np.frombuffer(raw, dtype=dtype, offset=84, count=tri_count).copy()
    xs = arr['verts'][:, :, 0].astype(np.float64)
    # Piecewise linear over [-1.5, 4.5], [4.5, 5.5], [5.5, 11.5]
    x_new = np.where(
        xs <= 4.5,
        -1.5 + (xs + 1.5) * (x_lo_new + 1.5) / 6.0,
        np.where(
            xs <= 5.5,
            x_lo_new + (xs - 4.5) * (x_hi_new - x_lo_new),
            x_hi_new + (xs - 5.5) * (11.5 - x_hi_new) / 6.0,
        ),
    )
    arr['verts'][:, :, 0] = x_new.astype('<f4')
    dst_stl.write_bytes(bytes(raw[:84]) + arr.tobytes())
    return dst_stl


@pytest.mark.slow
def test_r2_01_subvoxel_crossflow_slits_and_p2_tiny_self_intersection(tmp_path: Path):
    # P2 #3: 1e-4 mm scaled self-intersecting cube must still be caught!
    scale = 1e-4
    unit_tris = _cube_triangles((0.0, 0.0, 0.0), (scale, scale, scale))
    moved = (-0.25 * scale, 0.4 * scale, 0.6 * scale)
    tiny_si = [tuple(moved if pt == (scale, scale, scale) else pt for pt in tri) for tri in unit_tris]
    rep_tiny = inspect_binary_stl(_write_binary_stl(tmp_path / 'tiny_si.stl', tiny_si))
    assert rep_tiny['self_intersection_checked'] is True
    assert rep_tiny['self_intersections'] > 0
    assert rep_tiny['watertight_manifold'] is False

    # R2-01: Astra's exact 10 mm cube with 0.13 mm, 0.08 mm, shifted 0.08 mm, and 0.005 mm cross-flow slits.
    metal = np.ones((13, 13, 13), dtype=bool)
    metal[:, 3:5, 5:8] = False       # A
    metal[5:8, :, 9:11] = False      # B
    dom = [10.0, 10.0, 10.0]
    ports_cross = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[10.0, 10.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [0.0, 0.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [10.0, 10.0], [0.0, 10.0]]},
    ]
    seed_a_pts = np.array([[5.0, 2.5, 5.0]])
    seed_b_pts = np.array([[5.0, 5.0, 8.5]])

    clean_stl = _voxel_grid_to_stl(metal, (-1.5, -1.5, -1.5), 1.0, tmp_path / 'r2_clean.stl')
    for step in (0.15, 0.10):
        res_clean = audit_shelled_stl(
            clean_stl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=seed_a_pts, seed_b_pts_mm=seed_b_pts,
        )
        assert res_clean['passed'] is True
        assert res_clean['state'] == 'pass'

    m_leak = metal.copy()
    m_leak[6, 4, 7:10] = False
    base_leak = _voxel_grid_to_stl(m_leak, (-1.5, -1.5, -1.5), 1.0, tmp_path / 'r2_base_leak.stl')

    for tag, x_lo, x_hi in (
        ('slit_013', 5.01, 5.14),
        ('slit_008', 5.06, 5.14),
        ('slit_008_shift', 5.02, 5.10),
        ('slit_0005', 5.095, 5.100),
    ):
        slit_stl = _remap_stl_x(base_leak, tmp_path / f'{tag}.stl', x_lo, x_hi)
        for step in (0.15, 0.10):
            res = audit_shelled_stl(
                slit_stl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=seed_a_pts, seed_b_pts_mm=seed_b_pts,
            )
            assert res['stl']['single_closed_shell'] is True
            assert res['passed'] is False, f'{tag} at step={step} must NOT pass!'
            assert res['state'] in ('fail', 'unresolved')

    # Also verify a sub-voxel 0.08 mm unauthorized pinhole through the outer z_min shell into Channel A is caught!
    m_ext = metal.copy()
    m_ext[6, 4, 0:5] = False  # opens z_min [-1.5] directly into Channel A
    base_ext = _voxel_grid_to_stl(m_ext, (-1.5, -1.5, -1.5), 1.0, tmp_path / 'r2_base_ext.stl')
    slit_ext = _remap_stl_x(base_ext, tmp_path / 'r2_ext_008.stl', 5.06, 5.14)
    for step in (0.15, 0.10):
        res_ext = audit_shelled_stl(
            slit_ext, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=seed_a_pts, seed_b_pts_mm=seed_b_pts,
        )
        assert res_ext['stl']['single_closed_shell'] is True
        assert res_ext['passed'] is False, f'ext pinhole 0.08 mm at step={step} must NOT pass!'
        assert res_ext['state'] in ('fail', 'unresolved')


def test_r2_02_certified_bundle_seeds_diamond_no_metal_hits_and_rejects_nan_l(tmp_path: Path):
    from engineering.scripts.ntop_audit import _load_bundle_seeds

    dom = [14.0, 14.0, 14.0]
    n = 15
    xs = np.linspace(0.0, dom[0], n)
    ys = np.linspace(0.0, dom[1], n)
    zs = np.linspace(0.0, dom[2], n)
    xx, yy, zz = np.meshgrid(xs, ys, zs, indexing='ij')
    l_grid = 6.85 + 0.30 * (xx / dom[0]) * (1.0 - 0.3 * yy / dom[1])
    t_grid = 0.35 + 0.10 * (yy / dom[1]) * (1.0 - 0.2 * zz / dom[2])
    plan = solve_phase(dom, l_grid, t_grid, topology='Diamond', counts=(n, n, n), workers=2)

    # Emit phase_x/y/z, tfield, Lfield CSVs on the (n, n, n) grid matching v2 export layout.
    bdir = tmp_path / 'diamond_14'
    bdir.mkdir()
    zz_c, yy_c, xx_c = np.meshgrid(zs, ys, xs, indexing='ij')
    pts_grid = np.column_stack((xx_c.ravel(), yy_c.ravel(), zz_c.ravel()))
    smp = plan.sample(pts_grid)
    l_vals = l_grid.transpose(2, 1, 0).ravel()
    t_vals = t_grid.transpose(2, 1, 0).ravel()

    for name, col in (
        ('phase_x.csv', smp['P'][:, 0]),
        ('phase_y.csv', smp['P'][:, 1]),
        ('phase_z.csv', smp['P'][:, 2]),
        ('tfield.csv', t_vals),
        ('Lfield.csv', l_vals),
    ):
        arr = np.column_stack((pts_grid, col))
        np.savetxt(bdir / name, arr, delimiter=',', fmt='%.17g')

    mapping = {
        'domain_mm': dom,
        'tpms': {'topology': 'Diamond', 'delta_levelset': 0.0},
        'wall': {'Gmax': float(plan.g_max), 'epsG': float(plan.eps_g), 'R_mm': float(plan.radius)},
        'fields': {
            'L': {'min_mm': float(l_vals.min()), 'max_mm': float(l_vals.max())},
            't': {'min_mm': float(t_vals.min()), 'max_mm': float(t_vals.max())},
        },
    }
    s = 1.5
    origin = [-s, -s, -s]
    upper = [d + s for d in dom]

    for h in (0.15, 0.10):
        shape = tuple(max(6, int(np.ceil((upper[i] - origin[i]) / h))) for i in range(3))
        steps = [(upper[i] - origin[i]) / shape[i] for i in range(3)]
        sa, sb, meta = _load_bundle_seeds(bdir, mapping, origin, steps, shape)
        assert meta['A'] > 10 and meta['B'] > 10
        assert meta['min_certified_F_A_mm'] > 0.08
        assert meta['min_certified_F_B_mm'] > 0.08
        # Verify EVERY generated seed voxel center is strictly inside fluid (native F > 0.05 mm) on the right side!
        for mask, expected_sign in ((sa, -1.0), (sb, 1.0)):
            ii, jj, kk = np.nonzero(mask)
            pts = np.column_stack((
                origin[0] + (ii + 0.5) * steps[0],
                origin[1] + (jj + 0.5) * steps[1],
                origin[2] + (kk + 0.5) * steps[2],
            ))
            sampled = plan.sample(pts)
            assert np.all(sampled['F'] > 0.05)
            assert np.all(np.sign(sampled['q']) == expected_sign)

        # Wrong-side seeds and local seed blockage must both FAIL inspect_partition!
        metal_clean = np.ones(shape, dtype=bool)
        metal_clean[sa] = False
        metal_clean[sb] = False
        # Connect A cavity to x_min/x_max and B cavity to y_min/y_max via simple synthetic channels
        # around one verified A seed and one verified B seed to test seed mismatch & blockage directly.
        if h == 0.15:
            ia, ja, ka = [int(arr[0]) for arr in np.nonzero(sa)]
            ib, jb, kb = [int(arr[0]) for arr in np.nonzero(sb)]
            m_syn = np.ones((12, 12, 12), dtype=bool)
            m_syn[:, 2:4, 2:4] = False
            m_syn[7:9, :, 7:9] = False
            pt0, pt1, pt2, pt3 = [np.zeros_like(m_syn) for _ in range(4)]
            pt0[0, 2:4, 2:4] = True
            pt1[-1, 2:4, 2:4] = True
            pt2[7:9, 0, 7:9] = True
            pt3[7:9, -1, 7:9] = True
            sa_s, sb_s = np.zeros_like(m_syn), np.zeros_like(m_syn)
            sa_s[5, 2, 2] = True
            sb_s[7, 5, 7] = True
            assert inspect_partition(m_syn, (pt0, pt1, pt2, pt3), np.zeros_like(m_syn), sa_s, sb_s)['passed'] is True
            # Swapped sides MUST fail!
            assert inspect_partition(m_syn, (pt0, pt1, pt2, pt3), np.zeros_like(m_syn), sb_s, sa_s)['passed'] is False
            # Local blockage plugging the seed voxel MUST fail!
            m_blk = m_syn.copy()
            m_blk[5, 2, 2] = True
            assert inspect_partition(m_blk, (pt0, pt1, pt2, pt3), np.zeros_like(m_syn), sa_s, sb_s)['passed'] is False
            assert (ia, ja, ka) != (ib, jb, kb)

    # Injecting NaN into Lfield.csv must raise ValueError instead of silently dropping nodes!
    lines = (bdir / 'Lfield.csv').read_text(encoding='utf-8').splitlines()
    lines[10] = lines[10].rsplit(',', 1)[0] + ',nan'
    (bdir / 'Lfield.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='non-finite'):
        _load_bundle_seeds(bdir, mapping, origin, [0.15, 0.15, 0.15], (114, 114, 114))


def _mapped_voxel_grid_to_stl(
    metal: np.ndarray,
    x_edges: list[float],
    y_edges: list[float],
    z_edges: list[float],
    path: Path,
) -> Path:
    """Emit a watertight binary STL from a rectilinear grid with exact non-uniform axis edges."""
    nx, ny, nz = metal.shape
    assert len(x_edges) == nx + 1 and len(y_edges) == ny + 1 and len(z_edges) == nz + 1
    tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] = []
    padded = np.pad(metal, 1, mode='constant', constant_values=False)
    face_specs = [
        ((-1, 0, 0), ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0))),
        ((1, 0, 0), ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1))),
        ((0, -1, 0), ((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1))),
        ((0, 1, 0), ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0))),
        ((0, 0, -1), ((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0))),
        ((0, 0, 1), ((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1))),
    ]
    for (di, dj, dk), corners in face_specs:
        nbr = padded[1 + di : 1 + di + nx, 1 + dj : 1 + dj + ny, 1 + dk : 1 + dk + nz]
        exposed = metal & (~nbr)
        ii, jj, kk = np.nonzero(exposed)
        for i, j, k in zip(ii.tolist(), jj.tolist(), kk.tolist(), strict=True):
            pts = [(x_edges[i + c[0]], y_edges[j + c[1]], z_edges[k + c[2]]) for c in corners]
            tris.append((pts[0], pts[1], pts[2]))
            tris.append((pts[0], pts[2], pts[3]))
    return _write_binary_stl(path, tris)


@pytest.mark.slow
def test_r3_01_02_03_baffle_cap_protrusion_skin_slit_and_port_window_boundaries(tmp_path: Path):
    dom = [10.0, 10.0, 10.0]
    ports_cross = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[10.0, 10.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [0.0, 0.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [10.0, 10.0], [0.0, 10.0]]},
    ]
    sa_pts = np.array([[4.0, 2.5, 5.0], [6.0, 2.5, 5.0]])
    sb_pts = np.array([[5.0, 5.0, 8.5]])

    # R3-01a: 0.08 mm transverse metal baffle blocking Channel A (x in [5.06, 5.14]) + 0.005 mm razor baffle!
    for b_tag, x0, x1 in (('baffle_008', 5.06, 5.14), ('baffle_0005', 5.095, 5.100)):
        xe = [-1.5, 3.5, x0, x1, 6.5, 11.5]
        ye = [-1.5, 1.5, 3.5, 11.5]
        ze = [-1.5, 3.5, 6.5, 7.5, 9.5, 11.5]
        m = np.ones((5, 3, 5), dtype=bool)
        m[:, 1, 1] = False      # Channel A along x
        m[2, 1, 1] = True       # Solid transverse baffle across x in [x0, x1]
        m[1:4, :, 3] = False    # Channel B along y (x in [3.5, 6.5], z in [7.5, 9.5])
        stl_p = _mapped_voxel_grid_to_stl(m, xe, ye, ze, tmp_path / f'{b_tag}.stl')
        for step in (0.15, 0.10):
            res = audit_shelled_stl(
                stl_p, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=sa_pts, seed_b_pts_mm=sb_pts,
            )
            assert res['stl']['single_closed_shell'] is True
            assert res['passed'] is False, f'{b_tag} at step={step} MUST NOT pass!'

    # R3-01b: 0.04 mm exit cap sealing Ao (x in [11.46, 11.50]) MUST FAIL at both 0.15 and 0.10 mm!
    xe_cap = [-1.5, 3.5, 6.5, 11.46, 11.50]
    ye_cap = [-1.5, 1.5, 3.5, 11.5]
    ze_cap = [-1.5, 3.5, 6.5, 7.5, 9.5, 11.5]
    m_cap = np.ones((4, 3, 5), dtype=bool)
    m_cap[0:3, 1, 1] = False    # A stops at 11.46 -> capped by 0.04 mm solid skin at x in [11.46, 11.50]
    m_cap[1, :, 3] = False      # B runs along y
    cap_stl = _mapped_voxel_grid_to_stl(m_cap, xe_cap, ye_cap, ze_cap, tmp_path / 'cap_004.stl')
    for step in (0.15, 0.10):
        res_cap = audit_shelled_stl(
            cap_stl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_pts, seed_b_pts_mm=sb_pts,
        )
        assert res_cap['stl']['single_closed_shell'] is True
        assert res_cap['passed'] is False
        assert res_cap['exterior_faces_2d']['port_open_areas_mm2'][1] <= 1e-4

    # R3-02: Parallel x-channels with split windows on x_min/x_max.
    ports_split = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 4.0], [0.0, 10.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[10.0, 10.0], [0.0, 4.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'x_max', 'flow': [-1, 0, 0], 'ranges_mm': [[10.0, 10.0], [6.0, 10.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'x_min', 'flow': [-1, 0, 0], 'ranges_mm': [[0.0, 0.0], [6.0, 10.0], [0.0, 10.0]]},
    ]
    sa_par = np.array([[5.0, 2.5, 5.0]])
    sb_par = np.array([[5.0, 7.5, 5.0]])

    # R3-02a: 0.12 mm protrusion outside x_min [-1.62, -1.50] hiding a 0.08 mm cross-flow bridge [-1.60, -1.52]!
    xe_p = [-1.62, -1.60, -1.52, -1.50, 11.5]
    ye_p = [-1.5, 1.0, 1.5, 3.5, 6.5, 8.5, 9.0, 11.5]
    ze_p = [-1.5, 3.0, 3.5, 4.5, 5.5, 6.5, 7.0, 11.5]
    m_boss = np.zeros((4, 7, 7), dtype=bool)
    m_boss[3, :, :] = True               # Nominal OuterBox [-1.5, 11.5]^3
    m_boss[0:3, 1:6, 1:6] = True         # Protruding boss x in [-1.62, -1.50], y in [1,9], z in [3,7]
    m_boss[:, 2, 2:5] = False            # Channel A through boss and core
    m_boss[:, 4, 2:5] = False            # Channel B through boss and core
    m_boss[1, 3, 3] = False              # 0.08 mm cross-flow bridge inside boss x in [-1.60, -1.52]!
    boss_stl = _mapped_voxel_grid_to_stl(m_boss, xe_p, ye_p, ze_p, tmp_path / 'boss_bridge.stl')
    for step in (0.15, 0.10):
        res_boss = audit_shelled_stl(
            boss_stl, domain_mm=dom, ports=ports_split, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_par, seed_b_pts_mm=sb_par,
        )
        assert res_boss['stl']['single_closed_shell'] is True
        assert res_boss['passed'] is False

    # R3-02b: Micro-slit strictly inside nominal OuterBox at x in [-1.4998, -1.4992] MUST NOT pass!
    xe_in = [-1.5, -1.4998, -1.4992, 11.5]
    ye_in = [-1.5, 1.5, 3.5, 6.5, 8.5, 11.5]
    ze_in = [-1.5, 3.5, 4.5, 5.5, 6.5, 11.5]
    m_skin = np.ones((3, 5, 5), dtype=bool)
    m_skin[:, 1, 1:4] = False            # Channel A
    m_skin[:, 3, 1:4] = False            # Channel B
    m_skin[1, 2, 2] = False              # 0.0006 mm bridge right behind x = -1.5!
    skin_stl = _mapped_voxel_grid_to_stl(m_skin, xe_in, ye_in, ze_in, tmp_path / 'skin_slit.stl')
    for step in (0.15, 0.10):
        res_skin = audit_shelled_stl(
            skin_stl, domain_mm=dom, ports=ports_split, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_par, seed_b_pts_mm=sb_par,
        )
        assert res_skin['stl']['single_closed_shell'] is True
        assert res_skin['passed'] is False

    # R3-03a: Port overhang (A upper y = 3.699 vs Ai window upper y = 3.656172 -> 0.128484 mm2 leak) MUST FAIL!
    ports_tight = [dict(p) for p in ports_cross]
    ports_tight[0] = dict(ports_tight[0], ranges_mm=[[0.0, 0.0], [0.0, 3.656172], [0.0, 10.0]])
    xe_ov = [-1.5, 3.5, 6.5, 11.5]
    ye_ov = [-1.5, 1.5, 3.699, 11.5]
    ze_ov = [-1.5, 3.5, 6.5, 7.5, 9.5, 11.5]
    m_ov = np.ones((3, 3, 5), dtype=bool)
    m_ov[:, 1, 1] = False
    m_ov[1, :, 3] = False
    ov_stl = _mapped_voxel_grid_to_stl(m_ov, xe_ov, ye_ov, ze_ov, tmp_path / 'overhang.stl')
    for step in (0.15, 0.10):
        res_ov = audit_shelled_stl(
            ov_stl, domain_mm=dom, ports=ports_tight, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_pts, seed_b_pts_mm=sb_pts,
        )
        assert res_ov['stl']['single_closed_shell'] is True
        assert res_ov['passed'] is False
        assert res_ov['exterior_faces_2d']['passed'] is False

    # R3-03b: Legal flush edge (A y in [0.0, 3.5] touching full-face window [0, 24] at y=0, margin=0) MUST PASS!
    dom48 = [48.0, 24.0, 24.0]
    ports_48 = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 24.0], [0.0, 24.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[48.0, 48.0], [0.0, 24.0], [0.0, 24.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 48.0], [0.0, 0.0], [0.0, 24.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 48.0], [24.0, 24.0], [0.0, 24.0]]},
    ]
    for flush_tag, y_start in (('flush_zero', 0.0), ('inset_002', 0.02)):
        xe_f = [-1.5, 10.0, 13.0, 49.5]
        ye_f = [-1.5, y_start, 3.5, 25.5]
        ze_f = [-1.5, 3.5, 6.5, 7.5, 9.5, 25.5]
        m_f = np.ones((3, 3, 5), dtype=bool)
        m_f[:, 1, 1] = False
        m_f[1, :, 3] = False
        f_stl = _mapped_voxel_grid_to_stl(m_f, xe_f, ye_f, ze_f, tmp_path / f'{flush_tag}.stl')
        for step in (0.15, 0.10):
            res_f = audit_shelled_stl(
                f_stl, domain_mm=dom48, ports=ports_48, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=np.array([[24.0, 2.0, 5.0]]),
                seed_b_pts_mm=np.array([[11.5, 12.0, 8.5]]),
            )
            assert res_f['passed'] is True, f'{flush_tag} at step={step} should PASS, got {res_f["reasons"]}'
            assert res_f['state'] == 'pass'


def _r6_cross_fixture() -> tuple[list[float], list[dict], list[float], list[float], list[float], np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    dom = [10.0, 10.0, 10.0]
    ports_cross = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[10.0, 10.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [0.0, 0.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [10.0, 10.0], [0.0, 10.0]]},
    ]
    xe5 = [-1.5, 0.0, 3.5, 6.5, 8.5, 11.5]
    ye5 = [-1.5, 1.5, 2.1, 2.41, 2.59, 2.9, 3.5, 11.5]
    ze5 = [-1.5, 3.5, 5.06, 5.14, 5.86, 7.5, 9.5, 11.5]
    m6 = np.ones((5, 7, 7), dtype=bool)
    m6[:, 1:6, 1] = False            # A main through-channel: x all, y in [1.5, 3.5], z in [3.5, 5.06]
    m6[0, 3, 3] = False              # Narrow 0.18 mm blind mouth: x in [-1.5, 0], y in [2.41, 2.59], z in [5.14, 5.86]
    m6[1:4, 3, 3] = False            # Uniform-width 0.18 mm blind leg: x in [0, 8.5], y in [2.41, 2.59], z in [5.14, 5.86]
    m6[2, :, 5] = False              # B main: x in [3.5, 6.5], y all, z in [7.5, 9.5]
    sa_main_18 = np.array([[float(x), float(y), 4.0] for x in range(1, 10) for y in (2, 3)])
    sa_main_36 = np.array([[float(x), float(y), float(z)] for x in range(1, 10) for y in (2, 3) for z in (4, 5)])
    sb_grid_54 = np.array([[float(x), float(y), float(z)] for x in (4, 5, 6) for y in range(1, 10) for z in (8, 9)])
    return dom, ports_cross, xe5, ye5, ze5, m6, sa_main_18, sa_main_36, sb_grid_54


@pytest.mark.slow
def test_r4_01_02_wrong_side_microhole_same_port_blind_branch_and_micro_slit_baffle(tmp_path: Path):
    dom = [10.0, 10.0, 10.0]
    ports_cross = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'ranges_mm': [[0.0, 0.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'ranges_mm': [[10.0, 10.0], [0.0, 10.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [0.0, 0.0], [0.0, 10.0]]},
        {'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0], 'ranges_mm': [[0.0, 10.0], [10.0, 10.0], [0.0, 10.0]]},
    ]
    sa_two = np.array([[4.0, 2.5, 5.0], [6.0, 2.5, 5.0]])
    sb_one = np.array([[5.0, 5.0, 8.5]])

    # R4-01: 0.025 mm wrong-side micro-hole connecting B into Ai window [0, 3.635] at y in [3.605, 3.630], z in [8, 9]!
    ports_r401 = [dict(p) for p in ports_cross]
    ports_r401[0] = dict(ports_r401[0], ranges_mm=[[0.0, 0.0], [0.0, 3.635], [0.0, 10.0]])
    xe1 = [-1.5, 3.5, 6.5, 11.5]
    ye1 = [-1.5, 1.5, 3.5, 3.605, 3.630, 11.5]
    ze1 = [-1.5, 3.5, 6.5, 7.5, 8.0, 9.0, 9.5, 11.5]
    m1 = np.ones((3, 5, 7), dtype=bool)
    m1[:, 1, 1] = False            # A main: x all, y in [1.5, 3.5], z in [3.5, 6.5]
    m1[1, :, 3:6] = False          # B main: x in [3.5, 6.5], y all, z in [7.5, 9.5]
    m1[0, 3, 4] = False            # Wrong-side hole from x in [-1.5, 3.5] at y in [3.605, 3.630], z in [8, 9] into B!
    stl_r401 = _mapped_voxel_grid_to_stl(m1, xe1, ye1, ze1, tmp_path / 'r4_01_wrong_side.stl')
    for step in (0.15, 0.10):
        res = audit_shelled_stl(
            stl_r401, domain_mm=dom, ports=ports_r401, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_two, seed_b_pts_mm=sb_one,
        )
        assert res['stl']['single_closed_shell'] is True
        assert res['passed'] is False, f'R4-01 wrong-side hole at step={step} MUST NOT pass!'
        assert res['state'] in ('fail', 'unresolved')

    # R4-02: Same-port blind branch separated by 0.08 mm horizontal metal plate z in [5.06, 5.14]!
    # Lower branch runs through x; upper branch stops dead at x=8.5.
    xe2 = [-1.5, 3.5, 6.5, 8.5, 11.5]
    ye2 = [-1.5, 1.5, 3.5, 11.5]
    ze2 = [-1.5, 3.50, 5.06, 5.14, 6.50, 7.5, 9.5, 11.5]
    m2 = np.ones((4, 3, 7), dtype=bool)
    m2[:, 1, 1] = False            # A lower through-branch: z in [3.50, 5.06]
    m2[0:3, 1, 3] = False          # A upper blind branch: x in [-1.5, 8.5], z in [5.14, 6.50]
    m2[1, :, 5] = False            # B main: z in [7.5, 9.5]
    stl_r402 = _mapped_voxel_grid_to_stl(m2, xe2, ye2, ze2, tmp_path / 'r4_02_blind_branch.stl')
    for seed_case in (np.array([[4.0, 2.5, 5.8]]), np.array([[4.0, 2.5, 5.8], [4.0, 2.5, 4.0]])):
        for step in (0.15, 0.10):
            res = audit_shelled_stl(
                stl_r402, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=seed_case, seed_b_pts_mm=sb_one,
            )
            assert res['stl']['single_closed_shell'] is True
            assert res['passed'] is False, f'R4-02 blind branch at step={step} MUST NOT pass!'

    # Removing the 0.08 mm separating plate turns R4-02 into a valid merged A channel that PASSES!
    m2_open = m2.copy()
    m2_open[0:3, 1, 2] = False
    stl_r402_ok = _mapped_voxel_grid_to_stl(m2_open, xe2, ye2, ze2, tmp_path / 'r4_02_open_ok.stl')
    for step in (0.15, 0.10):
        res_ok = audit_shelled_stl(
            stl_r402_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=np.array([[4.0, 2.5, 5.8], [4.0, 2.5, 4.0]]), seed_b_pts_mm=sb_one,
        )
        assert res_ok['passed'] is True

    # P2 #2: 0.08 mm baffle with a real 0.008 mm through-slit (y in [2.496, 2.504]) MUST be unresolved (not false confirmed fail)!
    xe3 = [-1.5, 3.5, 5.06, 5.14, 6.5, 11.5]
    ye3 = [-1.5, 1.5, 2.496, 2.504, 3.5, 11.5]
    ze3 = [-1.5, 3.5, 6.5, 7.5, 9.5, 11.5]
    m3 = np.ones((5, 5, 5), dtype=bool)
    m3[:, 1:4, 1] = False          # Channel A
    m3[2, 1:4, 1] = True           # 0.08 mm baffle
    m3[2, 2, 1] = False            # 0.008 mm real open slit through baffle!
    m3[1:4, :, 3] = False          # Channel B
    stl_slit_baffle = _mapped_voxel_grid_to_stl(m3, xe3, ye3, ze3, tmp_path / 'p2_008_slit_baffle.stl')
    for step in (0.15, 0.10):
        res_sb = audit_shelled_stl(
            stl_slit_baffle, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_two, seed_b_pts_mm=sb_one,
        )
        assert res_sb['passed'] is False
        assert res_sb['state'] == 'unresolved'

    # R5-01: Unseeded narrow-mouth (0.18 mm) blind branch separated by 0.08 mm plate MUST FAIL even with ZERO seeds inside it!
    xe5 = [-1.5, 0.0, 3.5, 6.5, 8.5, 11.5]
    ye5 = [-1.5, 1.5, 2.1, 2.41, 2.59, 2.9, 3.5, 11.5]
    ze5 = [-1.5, 3.5, 5.06, 5.14, 5.86, 7.5, 9.5, 11.5]
    m5 = np.ones((5, 7, 7), dtype=bool)
    m5[:, 1:6, 1] = False            # A main through-channel: x all, y in [1.5, 3.5], z in [3.5, 5.06]
    m5[0, 3, 3] = False              # Narrow 0.18 mm blind-branch mouth at x in [-1.5, 0], y in [2.41, 2.59], z in [5.14, 5.86]
    m5[1:4, 2:5, 3] = False          # Blind-branch interior cavity: x in [0, 8.5], y in [2.1, 2.9], z in [5.14, 5.86]
    m5[2, :, 5] = False              # B main: x in [3.5, 6.5], y all, z in [7.5, 9.5]
    stl_r501 = _mapped_voxel_grid_to_stl(m5, xe5, ye5, ze5, tmp_path / 'r5_01_narrow_blind.stl')
    sa_main_18 = np.array([[float(x), float(y), 4.0] for x in range(1, 10) for y in (2, 3)])
    sa_main_36 = np.array([[float(x), float(y), float(z)] for x in range(1, 10) for y in (2, 3) for z in (4, 5)])
    sb_grid_54 = np.array([[float(x), float(y), float(z)] for x in (4, 5, 6) for y in range(1, 10) for z in (8, 9)])
    for sa_set in (sa_main_18, sa_main_36):
        for step in (0.15, 0.10, 0.075):
            res_nb = audit_shelled_stl(
                stl_r501, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=sa_set, seed_b_pts_mm=sb_grid_54,
            )
            assert res_nb['stl']['single_closed_shell'] is True
            assert res_nb['passed'] is False, f'R5-01 unseeded narrow blind branch at step={step} MUST NOT pass!'

    # Removing the 0.08 mm separating plate under [0,8.5]x[2.1,2.9] turns R5-01 into a valid connected A channel that PASSES!
    m5_open = m5.copy()
    m5_open[1:4, 2:5, 2] = False
    stl_r501_ok = _mapped_voxel_grid_to_stl(m5_open, xe5, ye5, ze5, tmp_path / 'r5_01_open_ok.stl')
    for sa_set in (sa_main_18, sa_main_36):
        for step in (0.15, 0.10, 0.075):
            res_nb_ok = audit_shelled_stl(
                stl_r501_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=sa_set, seed_b_pts_mm=sb_grid_54,
            )
            assert res_nb_ok['passed'] is True

    # P2 #2: Explicit seed strictly outside OuterBox (-5, 2.5, 5) MUST raise ValueError instead of silently clipping!
    with pytest.raises(ValueError, match='outside OuterBox'):
        audit_shelled_stl(
            stl_r501_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.15,
            seed_a_pts_mm=np.array([[-5.0, 2.5, 5.0]]), seed_b_pts_mm=sb_one,
        )


@pytest.mark.slow
def test_r6_01_uniform_narrow_blind_shifted_microslit_parallel_and_ring(tmp_path: Path):
    dom, ports_cross, xe5, ye5, ze5, m6, sa_main_18, sa_main_36, sb_grid_54 = _r6_cross_fixture()
    sb_one = np.array([[5.0, 5.0, 8.5]])

    # R6-01: Uniform-width 0.18 mm narrow blind branch (ZERO coarse definite_void voxels!) MUST FAIL across BOTH seed sets,
    # ALL three steps (0.15, 0.10, 0.075), AND shifted-grid steps (0.13, 0.11); removing the plate MUST PASS!
    stl_r601 = _mapped_voxel_grid_to_stl(m6, xe5, ye5, ze5, tmp_path / 'r6_01_uniform_narrow_blind.stl')
    for sa_set, steps_list in ((sa_main_18, (0.15, 0.10, 0.075, 0.13, 0.11)), (sa_main_36, (0.15, 0.10, 0.075))):
        for step in steps_list:
            res_u = audit_shelled_stl(
                stl_r601, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=sa_set, seed_b_pts_mm=sb_grid_54,
            )
            assert res_u['stl']['single_closed_shell'] is True
            assert res_u['exterior_faces_2d']['port_opening_counts'][0] == 2
            assert res_u['inner_surface_topology']['passed'] is False
            assert res_u['passed'] is False, f'R6-01 uniform 0.18 mm blind leg at step={step} MUST NOT pass!'
            assert res_u['state'] == 'fail'
            if step in (0.15, 0.10):
                # Voxel layer ALSO independently rejects the narrow unseeded blind opening!
                assert res_u['surface_band']['through_connectivity']['A'] in ('fail', 'unresolved')

    m6_open = m6.copy()
    m6_open[1:4, 3, 2] = False       # Remove 0.08 mm separating plate under [0,8.5]x[2.41,2.59]
    stl_r601_ok = _mapped_voxel_grid_to_stl(m6_open, xe5, ye5, ze5, tmp_path / 'r6_01_open_ok.stl')
    for sa_set, steps_list in ((sa_main_18, (0.15, 0.10, 0.075, 0.13, 0.11)), (sa_main_36, (0.15, 0.10, 0.075, 0.13))):
        for step in steps_list:
            res_u_ok = audit_shelled_stl(
                stl_r601_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=sa_set, seed_b_pts_mm=sb_grid_54,
            )
            assert res_u_ok['stl']['single_closed_shell'] is True
            assert res_u_ok['exterior_faces_2d']['port_opening_counts'][0] == 2
            assert res_u_ok['inner_surface_topology']['passed'] is True
            assert res_u_ok['passed'] is True, f'R6-01 open control at step={step} should PASS, got {res_u_ok["reasons"]}'

    # P2 #1: Single wall-adjacent fluid seed (4, 2, 5.0) at step=0.13 (parent center z=5.065 in metal) MUST PASS,
    # while a truly in-metal seed (4, 2, 5.10) in the 0.08 mm plate MUST FAIL!
    res_single_ok = audit_shelled_stl(
        stl_r601_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.13,
        seed_a_pts_mm=np.array([[4.0, 2.0, 5.0]]), seed_b_pts_mm=sb_grid_54,
    )
    assert res_single_ok['passed'] is True, f'Single fluid seed (4,2,5) at 0.13 failed: {res_single_ok["reasons"]}'
    res_metal_seed = audit_shelled_stl(
        stl_r601_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.13,
        seed_a_pts_mm=np.array([[4.0, 2.0, 5.10]]), seed_b_pts_mm=sb_grid_54,
    )
    assert res_metal_seed['passed'] is False

    # Grid-phase-shifted narrow leg (y shifted +0.05 mm to [2.46, 2.64]) MUST still FAIL closed / PASS open!
    ye6_shift = [-1.5, 1.5, 2.1, 2.46, 2.64, 2.9, 3.5, 11.5]
    stl_r601_sh = _mapped_voxel_grid_to_stl(m6, xe5, ye6_shift, ze5, tmp_path / 'r6_01_shift_blind.stl')
    stl_r601_sh_ok = _mapped_voxel_grid_to_stl(m6_open, xe5, ye6_shift, ze5, tmp_path / 'r6_01_shift_open.stl')
    for step in (0.15, 0.10):
        r_sh = audit_shelled_stl(
            stl_r601_sh, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert r_sh['passed'] is False and r_sh['state'] == 'fail'
        r_sh_ok = audit_shelled_stl(
            stl_r601_sh_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert r_sh_ok['passed'] is True, f'Shifted open control at step={step} failed: {r_sh_ok["reasons"]}'

    # Narrow 0.18 mm leg connected ONLY by a 0.008 mm micro-slit: inner_surface passes, voxel layer returns unresolved!
    xe6_sl = [-1.5, 0.0, 3.5, 4.996, 5.004, 6.5, 8.5, 11.5]
    m6_sl = np.ones((7, 7, 7), dtype=bool)
    m6_sl[:, 1:6, 1] = False
    m6_sl[0:6, 3, 3] = False         # Uniform 0.18 mm narrow leg x in [-1.5, 8.5]
    m6_sl[3, 3, 2] = False           # 0.008 mm real slit through the 0.08 mm separating plate at x in [4.996, 5.004]
    m6_sl[2:5, :, 5] = False         # B main x in [3.5, 6.5]
    stl_r601_sl = _mapped_voxel_grid_to_stl(m6_sl, xe6_sl, ye5, ze5, tmp_path / 'r6_01_microslit.stl')
    for step in (0.15, 0.10):
        r_sl = audit_shelled_stl(
            stl_r601_sl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert r_sl['stl']['single_closed_shell'] is True
        assert r_sl['inner_surface_topology']['passed'] is True
        assert r_sl['passed'] is False
        assert r_sl['state'] == 'unresolved'

    # R6-01 twin: Narrow 0.18 mm parallel DISCONNECTED A through-channel (open at BOTH Ai and Ao!) MUST FAIL!
    m6_par = m6.copy()
    m6_par[:, 3, 3] = False          # Runs all the way x in [-1.5, 11.5], completely separated by 0.08 mm plate!
    stl_r601_par = _mapped_voxel_grid_to_stl(m6_par, xe5, ye5, ze5, tmp_path / 'r6_01_parallel_disconnected.stl')
    for step in (0.15, 0.10):
        res_par = audit_shelled_stl(
            stl_r601_par, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert res_par['stl']['single_closed_shell'] is True
        assert res_par['inner_surface_topology']['a_through_components'] == 2
        assert res_par['passed'] is False
        assert res_par['state'] == 'fail'

    # Annular/ring opening control: metal pillar centered in Ai opening (nested CW hole inside CCW outer loop),
    # joined to the A channel side wall inside the core -> MUST count as 1 opening and PASS!
    xe_r = [-1.5, 0.5, 2.0, 3.5, 6.5, 11.5]
    ye_r = [-1.5, 1.5, 2.2, 2.8, 3.5, 11.5]
    ze_r = [-1.5, 3.5, 4.3, 4.9, 5.7, 7.5, 9.5, 11.5]
    m_ring = np.ones((5, 5, 7), dtype=bool)
    m_ring[:, 1:4, 1:4] = False      # A channel: y in [1.5, 3.5], z in [3.5, 5.7]
    m_ring[0:2, 2, 2] = True         # Metal island pillar flush on Ai (x in [-1.5, 2.0], y in [2.2, 2.8], z in [4.3, 4.9])
    m_ring[1, 2, 3] = True           # Strut attaching pillar to top A wall inside x in [0.5, 2.0] (single closed shell)
    m_ring[3, :, 5] = False          # B channel: x in [3.5, 6.5], z in [7.5, 9.5]
    stl_ring = _mapped_voxel_grid_to_stl(m_ring, xe_r, ye_r, ze_r, tmp_path / 'r6_ring_opening_ok.stl')
    res_ring = audit_shelled_stl(
        stl_ring, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.15,
        seed_a_pts_mm=np.array([[4.0, 2.5, 4.5]]), seed_b_pts_mm=sb_one,
    )
    assert res_ring['stl']['single_closed_shell'] is True
    assert res_ring['exterior_faces_2d']['port_opening_counts'][0] == 1
    assert res_ring['inner_surface_topology']['passed'] is True
    assert res_ring['passed'] is True, f'Ring opening positive control failed: {res_ring["reasons"]}'
    assert abs(res_ring['port_open_areas_mm2'][0] - 4.04) < 1e-4
    assert res_ring['port_open_areas_mm2'] == res_ring['exterior_faces_2d']['port_open_areas_mm2']

    # Round 8 P2: Repeated wall-adjacent seeds in same parent cell deduplicate micro-box work & charge total_sub_voxels!
    r_dup5 = audit_shelled_stl(
        stl_r601_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=0.13,
        seed_a_pts_mm=np.array([[4.0, 2.0, 5.0]] * 5), seed_b_pts_mm=sb_grid_54,
    )
    assert r_dup5['passed'] is True
    assert r_dup5['surface_band']['total_sub_voxels'] == res_single_ok['surface_band']['total_sub_voxels']
    assert r_dup5['surface_band']['total_sub_voxels'] >= 12 ** 3


@pytest.mark.slow
def test_r7_01_boundary_bevel_outward_boss_and_symmetric_parallel(tmp_path: Path):
    dom, ports_cross, xe5, ye5, ze5, m6, sa_main_18, sa_main_36, sb_grid_54 = _r6_cross_fixture()
    stl_r601 = _mapped_voxel_grid_to_stl(m6, xe5, ye5, ze5, tmp_path / 'r7_base_blind.stl')
    m6_open = m6.copy()
    m6_open[1:4, 3, 2] = False
    stl_r601_ok = _mapped_voxel_grid_to_stl(m6_open, xe5, ye5, ze5, tmp_path / 'r7_base_open.stl')
    m6_par = m6.copy()
    m6_par[:, 3, 3] = False
    stl_r601_par = _mapped_voxel_grid_to_stl(m6_par, xe5, ye5, ze5, tmp_path / 'r7_base_par.stl')
    xe6_sl = [-1.5, 0.0, 3.5, 4.996, 5.004, 6.5, 8.5, 11.5]
    m6_sl = np.ones((7, 7, 7), dtype=bool)
    m6_sl[:, 1:6, 1] = False
    m6_sl[0:6, 3, 3] = False
    m6_sl[3, 3, 2] = False
    m6_sl[2:5, :, 5] = False
    stl_r601_sl = _mapped_voxel_grid_to_stl(m6_sl, xe6_sl, ye5, ze5, tmp_path / 'r7_base_slit.stl')

    # R7-01: Single-vertex inward/outward boundary bevels, +0.002 mm outward boss on partition end,
    # symmetric inward bevels on parallel disconnected A channels, and combined bevel + 0.008 mm micro-slit!
    def _perturb_vertex_x(src_stl: Path, dst_stl: Path, replacements: list[tuple[tuple[float, float, float], float]]) -> Path:
        raw = bytearray(src_stl.read_bytes())
        ntri = int.from_bytes(raw[80:84], 'little')
        v_arr = np.ndarray((ntri, 3, 3), dtype='<f4', buffer=raw, offset=96, strides=(50, 12, 4))
        for target_pt, new_x in replacements:
            hit = (v_arr == np.array(target_pt, dtype='<f4')).all(axis=-1)
            assert int(hit.sum()) > 0
            v_arr[:, :, 0][hit] = np.float32(new_x)
        dst_stl.write_bytes(raw)
        return dst_stl

    for tag, new_x in (('in_008', -1.492), ('in_0001', -1.4999), ('in_04', -1.46), ('out_008', -1.508)):
        p_stl = _perturb_vertex_x(stl_r601, tmp_path / f'r7_01_{tag}.stl', [((-1.5, 2.41, 5.06), new_x)])
        for sa_set in (sa_main_18, sa_main_36) if tag in ('in_008', 'out_008') else (sa_main_18,):
            for step in (0.15, 0.10):
                r7 = audit_shelled_stl(
                    p_stl, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                    seed_a_pts_mm=sa_set, seed_b_pts_mm=sb_grid_54,
                )
                assert r7['stl']['single_closed_shell'] is True
                assert r7['exterior_faces_2d']['port_opening_counts'][0] == 2
                assert r7['inner_surface_topology']['passed'] is False
                assert r7['passed'] is False and r7['state'] == 'fail', f'R7-01 {tag} at step={step} MUST FAIL!'
                assert r7['surface_band']['through_connectivity']['A'] in ('fail', 'unresolved')

    # R7-01 outward metal boss [+0.002 mm] on partition end [-1.502, -1.5] x [2.41, 2.59] x [5.06, 5.14] MUST FAIL!
    xe_b = [-1.502, -1.5, 0.0, 3.5, 6.5, 8.5, 11.5]
    m_b = np.zeros((6, 7, 7), dtype=bool)
    m_b[1:, :, :] = m6
    m_b[0, 3, 2] = True
    stl_r7_boss = _mapped_voxel_grid_to_stl(m_b, xe_b, ye5, ze5, tmp_path / 'r7_01_boss_002.stl')
    for step in (0.15, 0.10):
        r7b = audit_shelled_stl(
            stl_r7_boss, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert r7b['stl']['single_closed_shell'] is True
        assert r7b['exterior_faces_2d']['port_opening_counts'][0] == 2
        assert abs(r7b['port_open_areas_mm2'][0] - 3.2496) < 1e-4
        assert r7b['inner_surface_topology']['passed'] is False
        assert r7b['passed'] is False and r7b['state'] == 'fail'

    # R7-01 symmetric inward 0.008 mm bevel on BOTH Ai & Ao of parallel disconnected A channels MUST FAIL!
    stl_r7_par = _perturb_vertex_x(
        stl_r601_par, tmp_path / 'r7_01_par_both.stl',
        [((-1.5, 2.41, 5.06), -1.492), ((11.5, 2.41, 5.06), 11.492)],
    )
    for step in (0.15, 0.10):
        r7p = audit_shelled_stl(
            stl_r7_par, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert r7p['stl']['single_closed_shell'] is True
        assert r7p['inner_surface_topology']['a_through_components'] == 2
        assert r7p['passed'] is False and r7p['state'] == 'fail'

    # R7-01 combined monster: inward bevel + 0.008 mm internal micro-slit -> Layer 2 passes, Layer 3 unresolved!
    stl_r7_slit = _perturb_vertex_x(stl_r601_sl, tmp_path / 'r7_01_bevel_microslit.stl', [((-1.5, 2.41, 5.06), -1.492)])
    for step in (0.15, 0.10):
        r7s = audit_shelled_stl(
            stl_r7_slit, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert r7s['exterior_faces_2d']['port_opening_counts'][0] == 2
        assert r7s['inner_surface_topology']['passed'] is True
        assert r7s['passed'] is False and r7s['state'] == 'unresolved'

    # R7-01 positive control: 664-tri open control with identical inward 0.008 mm vertex perturbation MUST PASS!
    stl_r7_ok = _perturb_vertex_x(stl_r601_ok, tmp_path / 'r7_01_open_in_008.stl', [((-1.5, 2.41, 5.06), -1.492)])
    for step in (0.15, 0.10):
        r7_ok = audit_shelled_stl(
            stl_r7_ok, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
            seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
        )
        assert r7_ok['exterior_faces_2d']['port_opening_counts'][0] == 2
        assert abs(r7_ok['port_open_areas_mm2'][0] - 3.2764) < 1e-4
        assert r7_ok['inner_surface_topology']['passed'] is True
        assert r7_ok['passed'] is True, f'R7-01 perturbed open control at step={step} failed: {r7_ok["reasons"]}'


@pytest.mark.slow
def test_r8_01_solid_boss_area_threshold_flip_and_engineering_scale(tmp_path: Path):
    dom, ports_cross, _xe5, _ye5, _ze5, _m6, sa_main_18, _sa36, sb_grid_54 = _r6_cross_fixture()

    # R8-01: Outward solid metal bosses INSIDE or OUTSIDE port windows MUST NEVER count as fluid opening area!
    # 1) 4-case threshold flip matrix (w in {0.009, 0.011} x boss in {False, True}) at h in {0.004, 0.0035}:
    pp_small = [
        {**p, 'ranges_mm': (np.array(p['ranges_mm']) * 0.05).tolist()}
        for p in ports_cross
    ]
    for w_mm, expect_pass in ((0.009, False), (0.011, True)):
        for has_boss in (False, True):
            xe_s = ([-0.076] if has_boss else []) + [-0.075, 0.0, 0.175, 0.325, 0.425, 0.575]
            ye_s = [-0.075, 0.075, 0.125 - w_mm / 2, 0.125 + w_mm / 2, 0.175, 0.20, 0.45, 0.575]
            ze_s = [-0.075, 0.05, 0.175, 0.21 - w_mm / 2, 0.21 + w_mm / 2, 0.253, 0.30, 0.375, 0.475, 0.575]
            i_off = int(has_boss)
            m_s = np.ones((5 + i_off, 7, 9), dtype=bool)
            m_s[i_off + 1 :, 1:4, 2:5] = False
            m_s[i_off, 2, 3] = False
            m_s[i_off + 2, :, 7] = False
            if has_boss:
                m_s[0] = False
                m_s[0, 5, 1:6] = True
            p_small = _mapped_voxel_grid_to_stl(m_s, xe_s, ye_s, ze_s, tmp_path / f'r8_01_{i_off}_{w_mm}.stl')
            for h_s in (0.004, 0.0035):
                r8 = audit_shelled_stl(
                    p_small, domain_mm=[0.5, 0.5, 0.5], ports=pp_small, t_shell_mm=0.075, step_mm=h_s,
                    seed_a_pts_mm=np.array([[0.2, 0.1, 0.2]]), seed_b_pts_mm=np.array([[0.25, 0.25, 0.4]]),
                )
                assert r8['stl']['single_closed_shell'] is True
                assert abs(r8['port_open_areas_mm2'][0] - w_mm * w_mm) < 1e-6
                assert r8['port_open_areas_mm2'] == r8['exterior_faces_2d']['port_open_areas_mm2']
                assert r8['passed'] is expect_pass, f'R8-01 w={w_mm} boss={has_boss} h={h_s} expected {expect_pass}, got {r8["reasons"]}'

    # 2) 10 mm engineering-scale solid boss INSIDE Ai (y in [4, 9], z in [1, 6]) & OUTSIDE Ai (y in [-1, -0.25], z in [1, 6]):
    xe10 = [-1.502, -1.5, 3.5, 6.5, 11.5]
    ye10 = [-1.5, -1.0, -0.25, 1.5, 3.5, 4.0, 9.0, 11.5]
    ze10 = [-1.5, 1.0, 3.5, 5.06, 6.0, 7.5, 9.5, 11.5]
    for b_name, y_sl in (('inside_ai', 5), ('outside_ai', 1)):
        m10 = np.zeros((4, 7, 7), dtype=bool)
        m10[1:, :, :] = True
        m10[1:, 3, 2] = False       # Channel A: y in [1.5, 3.5], z in [3.5, 5.06] -> 3.12 mm2
        m10[2, :, 5] = False        # Channel B: x in [3.5, 6.5], z in [7.5, 9.5]
        m10[0, y_sl, 1:4] = True    # 0.002 mm outward solid metal boss
        stl10 = _mapped_voxel_grid_to_stl(m10, xe10, ye10, ze10, tmp_path / f'r8_01_10mm_{b_name}.stl')
        for step in (0.15, 0.10):
            r10 = audit_shelled_stl(
                stl10, domain_mm=dom, ports=ports_cross, t_shell_mm=1.5, step_mm=step,
                seed_a_pts_mm=sa_main_18, seed_b_pts_mm=sb_grid_54,
            )
            assert r10['passed'] is True, f'R8-01 10mm {b_name} at step={step} failed: {r10["reasons"]}'
            assert abs(r10['port_open_areas_mm2'][0] - 3.12) < 1e-4
            assert r10['exterior_faces_2d']['unauthorized_open_areas_mm2']['x_min'] == 0.0
            assert r10['exterior_faces_2d']['unauthorized_rim_edges']['x_min'] == 0


@pytest.mark.parametrize('count', [15, 16])
def test_dynamic_exact_probe_thresholds(tmp_path, count):
    from tm1.applications.ntop import probes

    assert verify_probe_csv is probes.verify_probe_csv
    truth = [dict(xyz_mm=[i, 0, 0], P=[0.] * 3, J=[[0.] * 3 for _ in range(3)], F=0., T=1.) for i in range(count)]
    path = tmp_path / 'probes.csv'

    def check(*, phase=0., gradient=.01, surface=.02, xyz=.0001, rows=count, reverse=False):
        lines = [','.join(probes._MANDATORY_PROBE_COLS)]
        for i in range(rows):
            values = [i, 0, xyz, phase, 0, 0, gradient, *([0] * 8), surface]
            lines.append(','.join(map(str, values)))
        if reverse:
            lines[1:] = lines[:0:-1]
        path.write_bytes(('\n'.join(lines) + '\n').encode('ascii'))
        return verify_probe_csv(truth, path, L_ref_mm=2 * np.pi, t_min_mm=.3)

    assert check()['passed'] and check()['count'] == count
    assert not check(phase=.01)['passed']
    assert not check(gradient=float(np.nextafter(.01, 1)))['passed']
    assert not check(surface=float(np.nextafter(.02, 1)))['passed']
    assert not check(xyz=float(np.nextafter(.0001, 1)))['passed']
    assert not check(reverse=True)['passed']
    with pytest.raises(ValueError, match='row count'):
        check(rows=count - 1)
    with pytest.raises(ValueError, match='row count'):
        check(rows=count + 1)
    truth[-1]['P'][0] = True
    with pytest.raises(ValueError, match='Boolean'):
        check()
