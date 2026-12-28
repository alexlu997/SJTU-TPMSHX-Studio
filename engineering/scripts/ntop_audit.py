"""Independent geometric audit for Route 2 shelled cores, binary STLs, and nTop probe tables."""
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
import struct
import sys
from typing import Any

import numpy as np
from scipy import ndimage as ndi
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

_AXIS_INDEX = {'x': 0, 'y': 1, 'z': 2}
_CANONICAL_PORTS = (('A', 'inlet'), ('A', 'outlet'), ('B', 'inlet'), ('B', 'outlet'))
_MANDATORY_PROBE_COLS = (
    'x_mm', 'y_mm', 'z_mm',
    'Px', 'Py', 'Pz',
    'Jxx', 'Jxy', 'Jxz',
    'Jyx', 'Jyy', 'Jyz',
    'Jzx', 'Jzy', 'Jzz',
    'Fsolid',
)
_OPTIONAL_DIAG_COLS = ('residual', 'tangent', 'regular')
_OPTIONAL_FOOT_COLS = ('d_mm', 'T_foot_mm')
_ALLOWED_PROBE_COLS = frozenset((*_MANDATORY_PROBE_COLS, *_OPTIONAL_DIAG_COLS, *_OPTIONAL_FOOT_COLS))


def _count_non_manifold_vertices(faces: np.ndarray, num_verts: int) -> int:
    """Verify every vertex has a single closed fan of incident faces (catches vertex pinches)."""
    adj: list[dict[int, list[int]]] = [{} for _ in range(num_verts)]
    deg = np.zeros(num_verts, dtype=np.int64)
    for row in faces.tolist():
        a, b, c = row[0], row[1], row[2]
        adj[a].setdefault(b, []).append(c)
        adj[b].setdefault(c, []).append(a)
        adj[c].setdefault(a, []).append(b)
        deg[a] += 1
        deg[b] += 1
        deg[c] += 1

    bad = 0
    for v in range(num_verts):
        links = adj[v]
        if not links:
            continue
        if any(len(nxts) != 1 for nxts in links.values()):
            bad += 1
            continue
        start = next(iter(links))
        curr = start
        steps = 0
        limit = int(deg[v])
        while True:
            nxt_list = links.get(curr)
            if not nxt_list or len(nxt_list) != 1:
                steps = -1
                break
            curr = nxt_list[0]
            steps += 1
            if curr == start or steps > limit:
                break
        if curr != start or steps != limit:
            bad += 1
    return bad


def _segment_intersects_triangle(
    p0: np.ndarray,
    p1: np.ndarray,
    t0: np.ndarray,
    t1: np.ndarray,
    t2: np.ndarray,
    *,
    strict_endpoints: bool = False,
) -> bool:
    """Exact Möller-Trumbore segment-vs-triangle intersection test with scale-relative determinant threshold."""
    eps = 1e-11
    d = p1 - p0
    e1 = t1 - t0
    e2 = t2 - t0
    vol_scale = float(np.linalg.norm(d) * np.linalg.norm(e1) * np.linalg.norm(e2))
    if vol_scale <= 0.0:
        return False
    h = np.cross(d, e2)
    det = float(np.dot(e1, h))
    if abs(det) <= eps * vol_scale:
        return False
    inv = 1.0 / det
    s = p0 - t0
    u = float(np.dot(s, h)) * inv
    if u < -eps or u > 1.0 + eps:
        return False
    q = np.cross(s, e1)
    v = float(np.dot(d, q)) * inv
    if v < -eps or u + v > 1.0 + eps:
        return False
    t = float(np.dot(e2, q)) * inv
    if strict_endpoints:
        return eps < t < 1.0 - eps
    return -eps <= t <= 1.0 + eps


def _triangles_2d_overlap(a: np.ndarray, b: np.ndarray) -> bool:
    """2D separating-axis test for strictly overlapping coplanar triangles."""
    scale = max(float(np.ptp(a)), float(np.ptp(b)), 1e-12)
    eps = 1e-11 * scale
    for poly1, poly2 in ((a, b), (b, a)):
        for i in range(3):
            edge = poly1[(i + 1) % 3] - poly1[i]
            normal = np.array([-edge[1], edge[0]], dtype=np.float64)
            nlen = float(np.hypot(normal[0], normal[1]))
            if nlen <= eps:
                continue
            normal /= nlen
            p1 = poly1 @ normal
            p2 = poly2 @ normal
            if float(p1.max()) <= float(p2.min()) + eps or float(p2.max()) <= float(p1.min()) + eps:
                return False
    return True


def _pair_self_intersects(
    verts_a: np.ndarray,
    verts_b: np.ndarray,
    ids_a: tuple[int, int, int],
    ids_b: tuple[int, int, int],
) -> bool:
    """Return True if two triangles intersect improperly (crossing, piercing, or coplanar fold-back)."""
    shared = set(ids_a).intersection(ids_b)
    n_shared = len(shared)
    if n_shared >= 3:
        return True

    # Plane check for coplanar overlap / fold-back with scale-relative tolerances.
    e1a, e2a = verts_a[1] - verts_a[0], verts_a[2] - verts_a[0]
    e1b, e2b = verts_b[1] - verts_b[0], verts_b[2] - verts_b[0]
    n_a = np.cross(e1a, e2a)
    len_a = float(np.linalg.norm(n_a))
    n_b = np.cross(e1b, e2b)
    len_b = float(np.linalg.norm(n_b))
    tri_scale = max(
        float(np.linalg.norm(e1a)),
        float(np.linalg.norm(e2a)),
        float(np.linalg.norm(e1b)),
        float(np.linalg.norm(e2b)),
        1e-12,
    )
    area_eps = 1e-18 * tri_scale * tri_scale
    if len_a > area_eps and len_b > area_eps:
        ua = n_a / len_a
        ub = n_b / len_b
        dists = np.abs((verts_b - verts_a[0]) @ ua)
        if float(dists.max()) <= 1e-9 * tri_scale and abs(float(np.dot(ua, ub))) >= 1.0 - 1e-7:
            drop = int(np.argmax(np.abs(ua)))
            keep = [d for d in range(3) if d != drop]
            if _triangles_2d_overlap(verts_a[:, keep], verts_b[:, keep]):
                return True

    if n_shared == 2:
        # Edge-adjacent non-coplanar triangles only meet along their shared edge.
        return False

    if n_shared == 1:
        sv = next(iter(shared))
        opp_a = [k for k in range(3) if ids_a[k] != sv]
        opp_b = [k for k in range(3) if ids_b[k] != sv]
        if _segment_intersects_triangle(verts_a[opp_a[0]], verts_a[opp_a[1]], verts_b[0], verts_b[1], verts_b[2]):
            return True
        if _segment_intersects_triangle(verts_b[opp_b[0]], verts_b[opp_b[1]], verts_a[0], verts_a[1], verts_a[2]):
            return True
        return False

    # Disjoint triangles: check all 6 edges against the opposite triangle.
    for k in range(3):
        if _segment_intersects_triangle(verts_a[k], verts_a[(k + 1) % 3], verts_b[0], verts_b[1], verts_b[2]):
            return True
        if _segment_intersects_triangle(verts_b[k], verts_b[(k + 1) % 3], verts_a[0], verts_a[1], verts_a[2]):
            return True
    return False


def _detect_self_intersections(
    verts: np.ndarray,
    faces: np.ndarray,
    *,
    max_tris: int = 200_000,
) -> tuple[bool, int]:
    """Detect non-adjacent triangle-triangle intersections using AABB spatial hashing."""
    tri_count = len(verts)
    if tri_count > max_tris:
        return False, -1
    if tri_count <= 1:
        return True, 0

    bmin = verts.min(axis=1)
    bmax = verts.max(axis=1)
    mesh_span = max(float(np.max(bmax - bmin)), 1e-12)
    aabb_pad = 1e-11 * mesh_span
    faces_list = [tuple(row) for row in faces.tolist()]

    if tri_count <= 2048:
        hits = 0
        for i in range(tri_count):
            ov = (
                np.all(bmin[i + 1 :] <= bmax[i] + aabb_pad, axis=1)
                & np.all(bmax[i + 1 :] >= bmin[i] - aabb_pad, axis=1)
            )
            for rel_j in np.flatnonzero(ov).tolist():
                j = i + 1 + rel_j
                if _pair_self_intersects(verts[i], verts[j], faces_list[i], faces_list[j]):
                    hits += 1
        return True, hits

    # Spatial hash grid for larger meshes.
    spans = bmax - bmin
    pos_spans = spans[spans > 0]
    cell_size = max(float(np.median(pos_spans)) * 2.0 if pos_spans.size else 1e-12, 1e-12)
    origin = bmin.min(axis=0)
    lo_idx = np.floor((bmin - origin) / cell_size).astype(np.int64)
    hi_idx = np.floor((bmax - origin) / cell_size).astype(np.int64)

    grid: dict[tuple[int, int, int], list[int]] = {}
    for t in range(tri_count):
        x0, y0, z0 = lo_idx[t].tolist()
        x1, y1, z1 = hi_idx[t].tolist()
        # Guard against single giant triangle blowing up hash insertion.
        if (x1 - x0 + 1) * (y1 - y0 + 1) * (z1 - z0 + 1) > 4096:
            return False, -1
        for ix in range(x0, x1 + 1):
            for iy in range(y0, y1 + 1):
                for iz in range(z0, z1 + 1):
                    grid.setdefault((ix, iy, iz), []).append(t)

    checked_pairs: set[tuple[int, int]] = set()
    hits = 0
    for bucket in grid.values():
        m = len(bucket)
        if m < 2:
            continue
        for a in range(m):
            ti = bucket[a]
            bi_min = bmin[ti]
            bi_max = bmax[ti]
            for b in range(a + 1, m):
                tj = bucket[b]
                pair = (ti, tj) if ti < tj else (tj, ti)
                if pair in checked_pairs:
                    continue
                checked_pairs.add(pair)
                if (
                    bi_min[0] <= bmax[tj, 0] + aabb_pad and bmin[tj, 0] <= bi_max[0] + aabb_pad
                    and bi_min[1] <= bmax[tj, 1] + aabb_pad and bmin[tj, 1] <= bi_max[1] + aabb_pad
                    and bi_min[2] <= bmax[tj, 2] + aabb_pad and bmin[tj, 2] <= bi_max[2] + aabb_pad
                ):
                    if _pair_self_intersects(verts[ti], verts[tj], faces_list[ti], faces_list[tj]):
                        hits += 1
    return True, hits


def inspect_binary_stl(path: Path, *, max_self_intersection_tris: int = 200_000) -> dict[str, Any]:
    """Parse a binary STL and verify watertight, oriented, manifold, non-self-intersecting topology."""
    raw = path.read_bytes()
    if len(raw) < 84:
        raise ValueError(f'{path}: file too small ({len(raw)} bytes) to be a binary STL')
    tri_count = struct.unpack_from('<I', raw, 80)[0]
    expected_bytes = 84 + 50 * tri_count
    if len(raw) != expected_bytes:
        raise ValueError(
            f'{path}: size {len(raw)} bytes does not match binary STL header count {tri_count} '
            f'(expected {expected_bytes} bytes; ASCII STL is not supported)'
        )
    if tri_count == 0:
        raise ValueError(f'{path}: STL contains zero triangles')

    dtype = np.dtype([
        ('normal', '<f4', (3,)),
        ('verts', '<f4', (3, 3)),
        ('attr', '<u2'),
    ])
    records = np.frombuffer(raw, dtype=dtype, offset=84, count=tri_count)
    verts = np.asarray(records['verts'], dtype=np.float64)
    if not np.isfinite(verts).all():
        raise ValueError(f'{path}: STL contains non-finite vertex coordinates')

    v0, v1, v2 = verts[:, 0], verts[:, 1], verts[:, 2]
    cross = np.cross(v1 - v0, v2 - v0)
    double_area = np.linalg.norm(cross, axis=1)
    zero_area_faces = int(np.count_nonzero(double_area <= 1e-24))
    surface_area_mm2 = float(0.5 * np.sum(double_area))
    tri_signed_vols = np.einsum('ij,ij->i', v0, cross) / 6.0
    signed_volume_mm3 = float(np.sum(tri_signed_vols))

    # Map identical float32 vertices to integer IDs via canonicalized bit keys (no tolerance welding).
    raw_verts = np.array(records['verts'].reshape(-1, 3), dtype='<f4', copy=True)
    raw_verts[raw_verts == 0.0] = 0.0
    raw_bytes = np.ascontiguousarray(raw_verts).view(np.dtype((np.void, 12))).ravel()
    unique_v, inverse = np.unique(raw_bytes, return_inverse=True)
    num_verts = len(unique_v)
    faces = inverse.reshape(tri_count, 3)

    sorted_faces = np.sort(faces, axis=1)
    unique_faces = np.unique(sorted_faces, axis=0)
    duplicate_faces = int(tri_count - len(unique_faces))
    degenerate_index_faces = int(
        np.count_nonzero((faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2]) | (faces[:, 0] == faces[:, 2]))
    )

    # Directed half-edges (a -> b) vs canonical undirected edges (min, max).
    e01 = faces[:, [0, 1]]
    e12 = faces[:, [1, 2]]
    e20 = faces[:, [2, 0]]
    directed = np.vstack((e01, e12, e20))
    tri_ids = np.tile(np.arange(tri_count, dtype=np.int64), 3)
    undirected = np.sort(directed, axis=1)
    order = np.lexsort((undirected[:, 1], undirected[:, 0]))
    u_sorted = undirected[order]
    t_sorted = tri_ids[order]

    # Count undirected edge multiplicities and build face edge-adjacency graph.
    same_prev = np.zeros(len(u_sorted), dtype=bool)
    same_prev[1:] = np.all(u_sorted[1:] == u_sorted[:-1], axis=1)
    run_starts = np.flatnonzero(~same_prev)
    run_ends = np.append(run_starts[1:], len(u_sorted))
    u_counts = run_ends - run_starts
    open_edges = int(np.count_nonzero(u_counts == 1))
    non_manifold_edges = int(np.count_nonzero(u_counts > 2))

    # Edge-adjacency between triangles sharing a full edge (vertex-only pinches stay separate shells!).
    pair_starts = run_starts[u_counts == 2]
    ta = t_sorted[pair_starts]
    tb = t_sorted[pair_starts + 1]
    if len(ta):
        face_adj = coo_matrix(
            (np.ones(2 * len(ta), dtype=np.int8), (np.concatenate((ta, tb)), np.concatenate((tb, ta)))),
            shape=(tri_count, tri_count),
        )
        shell_count, tri_shells = connected_components(face_adj, directed=False)
    else:
        shell_count = tri_count
        tri_shells = np.arange(tri_count, dtype=np.int32)

    # For an oriented closed manifold, each directed half-edge appears exactly once.
    _, d_counts = np.unique(directed, axis=0, return_counts=True)
    orientation_conflicts = int(np.count_nonzero(d_counts != 1))

    # Verify every vertex has a single closed face ring (catches vertex pinches).
    non_manifold_vertices = (
        _count_non_manifold_vertices(faces, num_verts)
        if degenerate_index_faces == 0 and duplicate_faces == 0
        else -1
    )

    # Check non-adjacent triangle self-intersections (explicitly unresolved if tri_count exceeds cap).
    si_checked, self_intersections = _detect_self_intersections(
        verts, faces, max_tris=max_self_intersection_tris
    )

    shell_vols = np.bincount(tri_shells, weights=tri_signed_vols, minlength=shell_count)
    shell_volumes_mm3 = sorted((float(v) for v in shell_vols.tolist()), key=lambda x: -abs(x))
    positive_shells = int(np.count_nonzero(shell_vols > 0.0))
    negative_shells = int(np.count_nonzero(shell_vols < 0.0))

    bbox_min = verts.reshape(-1, 3).min(axis=0).tolist()
    bbox_max = verts.reshape(-1, 3).max(axis=0).tolist()
    passed = (
        signed_volume_mm3 > 0.0
        and zero_area_faces == 0
        and duplicate_faces == 0
        and degenerate_index_faces == 0
        and open_edges == 0
        and non_manifold_edges == 0
        and orientation_conflicts == 0
        and non_manifold_vertices == 0
        and si_checked
        and self_intersections == 0
    )
    return {
        'path': str(path),
        'bytes': len(raw),
        'triangles': int(tri_count),
        'vertices': int(num_verts),
        'bbox_min_mm': bbox_min,
        'bbox_max_mm': bbox_max,
        'extent_mm': [hi - lo for lo, hi in zip(bbox_min, bbox_max, strict=True)],
        'signed_volume_mm3': signed_volume_mm3,
        'surface_area_mm2': surface_area_mm2,
        'zero_area_faces': zero_area_faces,
        'duplicate_faces': duplicate_faces,
        'degenerate_index_faces': degenerate_index_faces,
        'open_edges': open_edges,
        'non_manifold_edges': non_manifold_edges,
        'non_manifold_vertices': non_manifold_vertices,
        'orientation_conflicts': orientation_conflicts,
        'self_intersection_checked': si_checked,
        'self_intersections': self_intersections,
        'shell_count': int(shell_count),
        'positive_volume_shells': positive_shells,
        'negative_volume_shells': negative_shells,
        'shell_volumes_mm3': shell_volumes_mm3[:16],
        'watertight_manifold': passed,
        'single_closed_shell': bool(passed and shell_count == 1 and positive_shells == 1 and negative_shells == 0),
    }


def _require_bool_3d(arr: Any, name: str, expected_shape: tuple[int, int, int] | None = None) -> np.ndarray:
    a = np.asarray(arr)
    if a.dtype != bool or a.ndim != 3 or a.size == 0:
        raise ValueError(f'{name} must be a non-empty 3D boolean array (got dtype={a.dtype}, shape={a.shape})')
    if expected_shape is not None and a.shape != expected_shape:
        raise ValueError(f'{name} shape {a.shape} does not match metal shape {expected_shape}')
    return a


def inspect_partition(
    metal: np.ndarray,
    port_touch: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    wrong_boundary: np.ndarray,
    seed_a: np.ndarray,
    seed_b: np.ndarray,
) -> dict[str, Any]:
    """Verify 6- and 26-neighbor metal complement isolation, port masks {3, 12}, exterior seal, and zero dead pockets."""
    metal_bool = _require_bool_3d(metal, 'metal')
    shape = metal_bool.shape
    if len(port_touch) != 4:
        raise ValueError(f'Expected 4 port_touch masks, got {len(port_touch)}')
    touches = tuple(_require_bool_3d(pt, f'port_touch[{i}]', shape) for i, pt in enumerate(port_touch))
    wrong_arr = _require_bool_3d(wrong_boundary, 'wrong_boundary', shape)
    seed_a_bool = _require_bool_3d(seed_a, 'seed_a', shape)
    seed_b_bool = _require_bool_3d(seed_b, 'seed_b', shape)

    reasons: list[str] = []

    # Independently derive all 6 exterior faces of metal_bool so unauthorized openings are always caught.
    exterior = np.zeros(shape, dtype=bool)
    exterior[0, :, :] = True
    exterior[-1, :, :] = True
    exterior[:, 0, :] = True
    exterior[:, -1, :] = True
    exterior[:, :, 0] = True
    exterior[:, :, -1] = True

    union_ports = np.zeros(shape, dtype=bool)
    for idx, pt in enumerate(touches):
        if np.any(pt & (~exterior)):
            reasons.append(f'port_{idx}_touches_interior_cells')
        for j in range(idx + 1, 4):
            if np.any(pt & touches[j]):
                reasons.append(f'port_{idx}_overlaps_port_{j}')
        union_ports |= pt

    unauth_exterior = exterior & (~metal_bool) & (~union_ports)
    effective_wrong = wrong_arr | unauth_exterior
    wrong_count = int(np.count_nonzero(effective_wrong))
    if wrong_count > 0:
        reasons.append(f'unauthorized exterior opening or wrong-phase boundary ({wrong_count} cells)')

    details: dict[str, Any] = {}
    for label, conn in (('6', 1), ('26', 3)):
        struct_conn = ndi.generate_binary_structure(3, conn)
        roots, void_count = ndi.label(~metal_bool, struct_conn)
        _, metal_count = ndi.label(metal_bool, struct_conn)

        tags = np.zeros(void_count + 1, dtype=np.uint8)
        port_issues: list[str] = []
        for idx, (bit, contact) in enumerate(zip((1, 2, 4, 8), touches, strict=True)):
            cells = roots[contact]
            if cells.size == 0:
                port_issues.append(f'port_{idx}_empty')
                continue
            if np.any(cells == 0):
                port_issues.append(f'port_{idx}_blocked_by_metal')
            tags[np.unique(cells[cells > 0])] |= bit

        masks = sorted(int(v) for v in tags[1:].tolist())
        seed_ok = True
        for s_name, s_mask, expected_mask in (('A', seed_a_bool, 3), ('B', seed_b_bool, 12)):
            if not np.any(s_mask):
                seed_ok = False
                port_issues.append(f'seed_{s_name}_empty')
            else:
                s_roots = roots[s_mask]
                if np.any(s_roots == 0) or not np.all(tags[s_roots] == expected_mask):
                    seed_ok = False
                    port_issues.append(f'seed_{s_name}_mask_mismatch')

        details[label] = {
            'metal_components': int(metal_count),
            'void_components': int(void_count),
            'cavity_masks': masks,
            'port_issues': port_issues,
            'seed_ok': seed_ok,
        }
        if metal_count != 1:
            reasons.append(f'{label}-adj metal components={metal_count} (expected 1)')
        if void_count != 2:
            reasons.append(f'{label}-adj void components={void_count} (expected 2; masks={masks})')
        elif masks != [3, 12]:
            reasons.append(f'{label}-adj cavity port masks={masks} (expected [3, 12])')
        if port_issues:
            reasons.extend(f'{label}-adj {issue}' for issue in port_issues)

    return {
        'passed': len(reasons) == 0,
        'wrong_boundary_cells': wrong_count,
        'connectivity': details,
        'reasons': reasons,
    }


def _finite_float(val: Any, label: str) -> float:
    if isinstance(val, bool):
        raise ValueError(f'{label}: boolean is not a valid float')
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f'{label}: non-finite value {val!r}')
    return out


def compute_port_boxes(
    ports: list[dict[str, Any]],
    domain_mm: list[float],
    *,
    t_shell_mm: float,
    eta_mm: float,
) -> dict[str, tuple[list[float], list[float]]]:
    """Compute the eight exact 3A extruded port-cutter corners (Ai/Ao/Bi/Bo lo/hi) in mm."""
    if len(domain_mm) != 3:
        raise ValueError(f'domain_mm must have 3 entries, got {domain_mm!r}')
    dom = [_finite_float(v, f'domain_mm[{i}]') for i, v in enumerate(domain_mm)]
    if any(v <= 0.0 for v in dom):
        raise ValueError(f'domain_mm must be positive finite, got {dom!r}')
    if not (math.isfinite(t_shell_mm) and t_shell_mm > 0):
        raise ValueError(f't_shell_mm must be positive finite, got {t_shell_mm!r}')
    if not (math.isfinite(eta_mm) and 0.0 < eta_mm < 0.5 * t_shell_mm):
        raise ValueError(f'eta_mm={eta_mm!r} must satisfy 0 < eta_mm < t_shell_mm / 2 ({0.5 * t_shell_mm})')

    key_map = {
        ('A', 'inlet'): ('Ai_lo', 'Ai_hi'),
        ('A', 'outlet'): ('Ao_lo', 'Ao_hi'),
        ('B', 'inlet'): ('Bi_lo', 'Bi_hi'),
        ('B', 'outlet'): ('Bo_lo', 'Bo_hi'),
    }
    if len(ports) != 4:
        raise ValueError(f'Expected 4 ports, found {len(ports)}')

    boxes: dict[str, tuple[list[float], list[float]]] = {}
    parsed: list[tuple[tuple[str, str], str, int, list[float], list[float]]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for port in ports:
        pair_key = (port['side'], port['role'])
        if pair_key not in key_map or pair_key in seen_pairs:
            raise ValueError(f'Unexpected or duplicate port identity: {pair_key!r}')
        seen_pairs.add(pair_key)
        face = str(port['face'])
        if len(face) < 5 or face[0] not in _AXIS_INDEX or face[1:] not in ('_min', '_max'):
            raise ValueError(f'Invalid port face: {face!r}')
        axis = _AXIS_INDEX[face[0]]
        is_max = face.endswith('_max')
        sgn = 1.0 if is_max else -1.0
        nu = [0, 0, 0]
        nu[axis] = int(sgn)
        expected_flow = [-v for v in nu] if port['role'] == 'inlet' else nu
        if list(port['flow']) != expected_flow:
            raise ValueError(
                f'Port {pair_key} on {face} has flow {port["flow"]!r}, expected {expected_flow!r}'
            )

        lo = [_finite_float(port['ranges_mm'][d][0], f'port {pair_key} lo[{d}]') for d in range(3)]
        hi = [_finite_float(port['ranges_mm'][d][1], f'port {pair_key} hi[{d}]') for d in range(3)]
        for d in range(3):
            if d == axis:
                continue
            if not (-1e-6 <= lo[d] < hi[d] <= dom[d] + 1e-6):
                raise ValueError(f'Port {pair_key} has invalid tangential range on axis {d}: [{lo[d]}, {hi[d]}]')
        face_coord = dom[axis] if is_max else 0.0
        if abs(lo[axis] - face_coord) > 1e-6 or abs(hi[axis] - face_coord) > 1e-6:
            raise ValueError(f'Port {pair_key} normal range [{lo[axis]}, {hi[axis]}] does not lie on {face}')
        parsed.append((pair_key, face, axis, list(lo), list(hi)))

        a = face_coord - sgn * eta_mm
        b = face_coord + sgn * (t_shell_mm + eta_mm)
        box_lo, box_hi = list(lo), list(hi)
        box_lo[axis], box_hi[axis] = (a, b) if a <= b else (b, a)
        boxes[f'{port["side"]}_{port["role"]}'] = (box_lo, box_hi)

    # Reject ANY two ports on the same face that overlap or touch (both opposite-side and same-side).
    for i in range(4):
        pair_i, face_i, axis_i, lo_i, hi_i = parsed[i]
        for j in range(i + 1, 4):
            pair_j, face_j, _, lo_j, hi_j = parsed[j]
            if face_i != face_j:
                continue
            overlap = True
            for d in range(3):
                if d == axis_i:
                    continue
                if hi_i[d] < lo_j[d] - 1e-6 or hi_j[d] < lo_i[d] - 1e-6:
                    overlap = False
                    break
            if overlap:
                raise ValueError(
                    f'Same-face ports ({pair_i[0]} {pair_i[1]} and {pair_j[0]} {pair_j[1]} on {face_i}) '
                    'overlap or touch; separate windows or a custom manifold is required'
                )

    if len(boxes) != 4:
        raise ValueError(f'Expected 4 distinct ports, computed {len(boxes)}')
    return boxes


def audit_shelled_field(
    plan: Any,
    ports: list[dict[str, Any]],
    *,
    t_shell_mm: float = 1.5,
    step_mm: float | None = None,
) -> dict[str, Any]:
    """Evaluate 3A straight-extruded shelled metal complement in memory and run partition checks."""
    domain = [_finite_float(d, f'domain_mm[{i}]') for i, d in enumerate(plan.domain_mm)]
    s = _finite_float(t_shell_mm, 't_shell_mm')
    h = min(float(plan.t_min) / 3.0, float(plan.L_min) / 12.0) if step_mm is None else _finite_float(step_mm, 'step_mm')
    if h <= 0.0:
        raise ValueError('step_mm must be positive finite')
    compute_port_boxes(ports, domain, t_shell_mm=s, eta_mm=min(0.1, 0.25 * s))
    by_id = {(p['side'], p['role']): p for p in ports}
    ordered_ports = [by_id[k] for k in _CANONICAL_PORTS]
    seed_margin = min(0.05, 0.1 * float(plan.t_min))

    axes = []
    for d in domain:
        n = max(6, int(math.ceil((d + 2.0 * s) / h)))
        step = (d + 2.0 * s) / n
        axes.append(-s + (np.arange(n) + 0.5) * step)
    steps = [float(a[1] - a[0]) for a in axes]
    shape = tuple(len(a) for a in axes)
    voxel_vol = float(math.prod(steps))

    gx, gy, gz = axes
    in_core_x = (gx >= 0.0) & (gx <= domain[0])
    in_core_y = (gy >= 0.0) & (gy <= domain[1])
    in_core_z = (gz >= 0.0) & (gz <= domain[2])

    px = np.clip(gx, 0.0, domain[0])
    py = np.clip(gy, 0.0, domain[1])
    pz = np.clip(gz, 0.0, domain[2])

    metal = np.ones(shape, dtype=bool)
    fa_core_sign = np.zeros(shape, dtype=bool)
    fb_core_sign = np.zeros(shape, dtype=bool)

    port_masks = []
    for port in ordered_ports:
        face = port['face']
        axis = _AXIS_INDEX[face[0]]
        is_max = face.endswith('_max')
        coords_1d = [gx, gy, gz]
        m_1d = []
        for d in range(3):
            if d == axis:
                m_1d.append(coords_1d[d] >= domain[d] if is_max else coords_1d[d] <= 0.0)
            else:
                lo_d, hi_d = port['ranges_mm'][d]
                m_1d.append((coords_1d[d] >= lo_d) & (coords_1d[d] <= hi_d))
        port_masks.append(m_1d)

    yy, zz = np.meshgrid(py, pz, indexing='ij')
    yz_pts = np.column_stack((yy.ravel(), zz.ravel()))
    slice_n = yz_pts.shape[0]
    core_yz = in_core_y[:, None] & in_core_z[None, :]

    bad_sample_count = 0
    first_bad_xyz: list[float] | None = None

    for ix in range(shape[0]):
        pts = np.empty((slice_n, 3), dtype=np.float64)
        pts[:, 0] = px[ix]
        pts[:, 1:] = yz_pts
        sampled = plan.sample(pts)

        q_arr = np.asarray(sampled['q'], dtype=np.float64)
        d_arr = np.asarray(sampled['d'], dtype=np.float64)
        t_arr = np.asarray(sampled['T'], dtype=np.float64)
        f_arr = np.asarray(sampled['F'], dtype=np.float64)
        res_arr = np.asarray(sampled['resolved'], dtype=bool)

        bad_mask = (
            (~res_arr)
            | (~np.isfinite(q_arr))
            | (~np.isfinite(d_arr))
            | (~np.isfinite(t_arr))
            | (~np.isfinite(f_arr))
            | (t_arr <= 0.0)
            | (np.abs(f_arr - (np.abs(d_arr) - 0.5 * t_arr)) > 1e-8)
        )
        if np.any(bad_mask):
            bad_indices = np.flatnonzero(bad_mask)
            bad_sample_count += int(bad_indices.size)
            if first_bad_xyz is None:
                first_bad_xyz = pts[int(bad_indices[0])].tolist()

        d_signed = np.where(q_arr < 0.0, -np.abs(d_arr), np.where(q_arr > 0.0, np.abs(d_arr), 0.0))
        half_t = 0.5 * t_arr
        is_a = (d_signed + half_t < 0.0).reshape(shape[1], shape[2])
        is_b = (-d_signed + half_t < 0.0).reshape(shape[1], shape[2])

        in_core_slice = core_yz if in_core_x[ix] else np.zeros((shape[1], shape[2]), dtype=bool)
        win_a = in_core_slice.copy()
        win_b = in_core_slice.copy()
        for p_idx, port in enumerate(ordered_ports):
            m_x, m_y, m_z = port_masks[p_idx]
            if m_x[ix]:
                p_yz = m_y[:, None] & m_z[None, :]
                if port['side'] == 'A':
                    win_a |= p_yz
                else:
                    win_b |= p_yz

        va = is_a & win_a
        vb = is_b & win_b
        metal[ix] = ~(va | vb)
        if in_core_x[ix]:
            f_vals = f_arr.reshape(shape[1], shape[2])
            fa_core_sign[ix] = is_a & core_yz & (f_vals > seed_margin)
            fb_core_sign[ix] = is_b & core_yz & (f_vals > seed_margin)

    exterior = np.zeros(shape, dtype=bool)
    exterior[0, :, :] = True
    exterior[-1, :, :] = True
    exterior[:, 0, :] = True
    exterior[:, -1, :] = True
    exterior[:, :, 0] = True
    exterior[:, :, -1] = True

    allowed_ext = np.zeros(shape, dtype=bool)
    port_touch_list: list[np.ndarray] = []
    port_areas_mm2: list[float] = []
    for p_idx, port in enumerate(ordered_ports):
        face = port['face']
        axis = _AXIS_INDEX[face[0]]
        is_max = face.endswith('_max')
        m_x, m_y, m_z = port_masks[p_idx]
        face_mask = np.zeros(shape, dtype=bool)
        if axis == 0:
            idx_face = -1 if is_max else 0
            face_mask[idx_face, :, :] = m_y[:, None] & m_z[None, :]
            cell_area = steps[1] * steps[2]
        elif axis == 1:
            idx_face = -1 if is_max else 0
            face_mask[:, idx_face, :] = m_x[:, None] & m_z[None, :]
            cell_area = steps[0] * steps[2]
        else:
            idx_face = -1 if is_max else 0
            face_mask[:, :, idx_face] = m_x[:, None] & m_y[None, :]
            cell_area = steps[0] * steps[1]
        allowed_ext |= face_mask
        open_cells = face_mask & (~metal)
        port_touch_list.append(open_cells)
        port_areas_mm2.append(float(np.count_nonzero(open_cells) * cell_area))

    wrong_boundary = exterior & (~metal) & (~allowed_ext)
    partition = inspect_partition(
        metal,
        (port_touch_list[0], port_touch_list[1], port_touch_list[2], port_touch_list[3]),
        wrong_boundary,
        fa_core_sign & (~metal),
        fb_core_sign & (~metal),
    )

    if bad_sample_count > 0:
        partition['passed'] = False
        partition['reasons'].append(
            f'unresolved or invalid native phase samples ({bad_sample_count} points; first at {first_bad_xyz})'
        )

    outer_vol = float(math.prod(d + 2.0 * s for d in domain))
    metal_vol = float(np.count_nonzero(metal) * voxel_vol)
    void_vol = float(np.count_nonzero(~metal) * voxel_vol)
    return {
        'passed': bool(partition['passed'] and bad_sample_count == 0),
        'shape': list(shape),
        'steps_mm': steps,
        't_shell_mm': s,
        'bad_sample_count': bad_sample_count,
        'first_bad_xyz_mm': first_bad_xyz,
        'outer_volume_mm3': outer_vol,
        'metal_volume_mm3': metal_vol,
        'void_volume_mm3': void_vol,
        'closure_error_rel': abs(metal_vol + void_vol - outer_vol) / outer_vol,
        'port_open_areas_mm2': port_areas_mm2,
        'partition': partition,
    }


def _read_binary_stl_arrays(stl_path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Read triangle vertices as (verts_f64, raw_verts_f32) from a binary STL."""
    raw = stl_path.read_bytes()
    tri_count = struct.unpack_from('<I', raw, 80)[0]
    dtype = np.dtype([('normal', '<f4', (3,)), ('verts', '<f4', (3, 3)), ('attr', '<u2')])
    records = np.frombuffer(raw, dtype=dtype, offset=84, count=tri_count)
    raw_f32 = np.array(records['verts'], dtype='<f4', copy=True)
    return np.asarray(raw_f32, dtype=np.float64), raw_f32


def _read_binary_stl_verts(stl_path: Path) -> np.ndarray:
    """Read triangle vertices (N, 3, 3) float64 from a binary STL."""
    verts, _ = _read_binary_stl_arrays(stl_path)
    return verts


def _voxelize_verts(
    verts: np.ndarray,
    origin_mm: list[float],
    upper_mm: list[float],
    shape: tuple[int, int, int],
) -> np.ndarray:
    """Voxelize closed triangle vertices inside [origin, upper] via half-open X-ray parity."""
    nx, ny, nz = shape
    dx = (upper_mm[0] - origin_mm[0]) / nx
    dy = (upper_mm[1] - origin_mm[1]) / ny
    dz = (upper_mm[2] - origin_mm[2]) / nz
    gx = origin_mm[0] + (np.arange(nx) + 0.5) * dx
    gy = origin_mm[1] + (np.arange(ny) + 0.5) * dy
    gz = origin_mm[2] + (np.arange(nz) + 0.5) * dz

    # Small irrational-like transverse ray offset avoids coplanar edges/vertices deterministically.
    ry_all = gy + 1.37e-9 * dy
    rz_all = gz + 2.91e-9 * dz

    hits: list[list[float]] = [[] for _ in range(ny * nz)]
    tri_count = len(verts)
    for t in range(tri_count):
        v0, v1, v2 = verts[t, 0], verts[t, 1], verts[t, 2]
        y0, y1, y2 = v0[1], v1[1], v2[1]
        z0, z1, z2 = v0[2], v1[2], v2[2]
        det = (y1 - y0) * (z2 - z0) - (y2 - y0) * (z1 - z0)
        if abs(det) <= 1e-18:
            continue
        ymin, ymax = min(y0, y1, y2), max(y0, y1, y2)
        zmin, zmax = min(z0, z1, z2), max(z0, z1, z2)
        iy0 = max(0, int(math.floor((ymin - origin_mm[1]) / dy - 0.5)))
        iy1 = min(ny - 1, int(math.ceil((ymax - origin_mm[1]) / dy - 0.5)))
        iz0 = max(0, int(math.floor((zmin - origin_mm[2]) / dz - 0.5)))
        iz1 = min(nz - 1, int(math.ceil((zmax - origin_mm[2]) / dz - 0.5)))
        if iy0 > iy1 or iz0 > iz1:
            continue
        rys = ry_all[iy0 : iy1 + 1][:, None]
        rzs = rz_all[iz0 : iz1 + 1][None, :]
        inv = 1.0 / det
        u = ((rys - y0) * (z2 - z0) - (y2 - y0) * (rzs - z0)) * inv
        v = ((y1 - y0) * (rzs - z0) - (rys - y0) * (z1 - z0)) * inv
        inside = (u >= 0.0) & (v >= 0.0) & (u + v <= 1.0)
        if not np.any(inside):
            continue
        ii, jj = np.nonzero(inside)
        xs = v0[0] + u[ii, jj] * (v1[0] - v0[0]) + v[ii, jj] * (v2[0] - v0[0])
        for a, b, xval in zip(ii.tolist(), jj.tolist(), xs.tolist(), strict=True):
            hits[(iy0 + a) * nz + (iz0 + b)].append(xval)

    metal = np.zeros(shape, dtype=bool)
    for flat_yz, xs in enumerate(hits):
        if not xs:
            continue
        xs.sort()
        iy, iz = divmod(flat_yz, nz)
        # Count crossings strictly greater than gx -> odd count means inside solid.
        idx = np.searchsorted(xs, gx, side='right')
        metal[:, iy, iz] = ((len(xs) - idx) & 1) == 1
    return metal


def voxelize_binary_stl(
    stl_path: Path,
    origin_mm: list[float],
    upper_mm: list[float],
    shape: tuple[int, int, int],
) -> np.ndarray:
    """Independently voxelize a closed binary STL inside [origin, upper] via half-open X-ray parity."""
    verts = _read_binary_stl_verts(stl_path)
    return _voxelize_verts(verts, origin_mm, upper_mm, shape)


def _clip_poly_2d_rect(
    poly: list[tuple[float, float]],
    u0: float,
    u1: float,
    v0: float,
    v1: float,
) -> list[tuple[float, float]]:
    """Sutherland-Hodgman clip of a 2D polygon against [u0, u1] x [v0, v1]."""
    def _clip_edge(
        pts: list[tuple[float, float]],
        inside_fn,
        intersect_fn,
    ) -> list[tuple[float, float]]:
        if not pts:
            return []
        out: list[tuple[float, float]] = []
        prev = pts[-1]
        prev_in = inside_fn(prev)
        for curr in pts:
            curr_in = inside_fn(curr)
            if curr_in:
                if not prev_in:
                    out.append(intersect_fn(prev, curr))
                out.append(curr)
            elif prev_in:
                out.append(intersect_fn(prev, curr))
            prev, prev_in = curr, curr_in
        return out

    def _ix_u(bound: float):
        def _fn(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
            du = b[0] - a[0]
            t = 0.0 if abs(du) <= 1e-30 else (bound - a[0]) / du
            return (bound, a[1] + t * (b[1] - a[1]))
        return _fn

    def _ix_v(bound: float):
        def _fn(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
            dv = b[1] - a[1]
            t = 0.0 if abs(dv) <= 1e-30 else (bound - a[1]) / dv
            return (a[0] + t * (b[0] - a[0]), bound)
        return _fn

    res = _clip_edge(poly, lambda p: p[0] >= u0, _ix_u(u0))
    res = _clip_edge(res, lambda p: p[0] <= u1, _ix_u(u1))
    res = _clip_edge(res, lambda p: p[1] >= v0, _ix_v(v0))
    res = _clip_edge(res, lambda p: p[1] <= v1, _ix_v(v1))
    return res


def _signed_area_2d(poly: list[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % n]
        acc += x0 * y1 - x1 * y0
    return 0.5 * acc


def _poly_area_2d(poly: list[tuple[float, float]]) -> float:
    return abs(_signed_area_2d(poly))


def _points_in_poly_2d(u: np.ndarray, v: np.ndarray, poly: list[tuple[float, float]]) -> np.ndarray:
    """Vectorized even-odd ray-casting point-in-polygon test in 2D."""
    n = len(poly)
    inside = np.zeros(u.shape, dtype=bool)
    if n < 3 or u.size == 0:
        return inside
    p = np.asarray(poly, dtype=np.float64)
    x0, y0 = p[:, 0], p[:, 1]
    x1, y1 = np.roll(x0, -1), np.roll(y0, -1)
    for i in range(n):
        yi0, yi1 = y0[i], y1[i]
        cond = (yi0 > v) != (yi1 > v)
        if np.any(cond):
            x_int = x0[i] + (v[cond] - yi0) * (x1[i] - x0[i]) / (yi1 - yi0)
            inside[cond] ^= u[cond] < x_int
    return inside


def _points_in_opening_2d(
    u: np.ndarray,
    v: np.ndarray,
    outer_poly: list[tuple[float, float]],
    hole_polys: list[list[tuple[float, float]]],
) -> np.ndarray:
    inside = _points_in_poly_2d(u, v, outer_poly)
    if not np.any(inside):
        return inside
    for hole in hole_polys:
        inside &= ~_points_in_poly_2d(u, v, hole)
    return inside


def _poly_witness_2d(
    outer_poly: list[tuple[float, float]],
    hole_polys: list[list[tuple[float, float]]] = (),
) -> tuple[float, float]:
    """Compute a strictly interior 2D witness point maximizing horizontal chord width inside outer_poly \\ holes."""
    all_loops = [outer_poly, *hole_polys]
    ys = sorted({pt[1] for lp in all_loops for pt in lp})
    best_w = -1.0
    best_pt: tuple[float, float] | None = None
    for idx in range(len(ys) - 1):
        y_mid = 0.5 * (ys[idx] + ys[idx + 1])
        if ys[idx + 1] - ys[idx] <= 1e-12:
            continue
        xs: list[float] = []
        for lp in all_loops:
            m = len(lp)
            for i in range(m):
                x0, y0 = lp[i]
                x1, y1 = lp[(i + 1) % m]
                if (y0 > y_mid) != (y1 > y_mid):
                    xs.append(x0 + (y_mid - y0) * (x1 - x0) / (y1 - y0))
        xs.sort()
        for k in range(0, len(xs) - 1, 2):
            w = xs[k + 1] - xs[k]
            if w > best_w:
                best_w = w
                best_pt = (0.5 * (xs[k] + xs[k + 1]), y_mid)
    if best_pt is not None:
        return best_pt
    arr = np.asarray(outer_poly, dtype=np.float64)
    return (float(arr[:, 0].mean()), float(arr[:, 1].mean()))


def _complement_intervals_1d(lo: float, hi: float, covered: list[tuple[float, float]], tol: float = 1e-5) -> list[tuple[float, float]]:
    if hi - lo <= tol:
        return []
    segs = sorted((max(lo, min(a, b)), min(hi, max(a, b))) for a, b in covered if max(a, b) > lo + tol and min(a, b) < hi - tol)
    merged: list[tuple[float, float]] = []
    for a, b in segs:
        if not merged or a > merged[-1][1] + tol:
            merged.append((a, b))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
    out: list[tuple[float, float]] = []
    cur = lo
    for a, b in merged:
        if a > cur + tol:
            out.append((cur, a))
        cur = max(cur, b)
    if hi > cur + tol:
        out.append((cur, hi))
    return out


def _opening_rect_overlap_area_2d(
    op: dict[str, Any],
    wu0: float,
    wu1: float,
    wv0: float,
    wv1: float,
) -> float:
    """Compute exact 2D overlap area between opening (outer_poly \\ hole_polys) and axis-aligned rectangle."""
    if op['u_max'] <= wu0 + 1e-12 or op['u_min'] >= wu1 - 1e-12 or op['v_max'] <= wv0 + 1e-12 or op['v_min'] >= wv1 - 1e-12:
        return 0.0
    if op['u_min'] >= wu0 - 1e-9 and op['u_max'] <= wu1 + 1e-9 and op['v_min'] >= wv0 - 1e-9 and op['v_max'] <= wv1 + 1e-9:
        return float(op['area_mm2'])
    out_a = _poly_area_2d(_clip_poly_2d_rect(op['outer_poly'], wu0, wu1, wv0, wv1))
    hole_a = sum(_poly_area_2d(_clip_poly_2d_rect(h, wu0, wu1, wv0, wv1)) for h in op['hole_polys'])
    return max(0.0, float(out_a - hole_a))


def _extract_face_openings_2d(
    directed_void_left_edges: list[tuple[int, int, tuple[float, float], tuple[float, float]]],
    frame_covered: dict[str, list[tuple[float, float]]],
    u_lo: float,
    u_hi: float,
    v_lo: float,
    v_hi: float,
    win_rects: list[tuple[int, float, float, float, float]],
    fname: str,
    axis: int,
    ua: int,
    va: int,
    rim_tol: float,
    empty_face_is_fluid: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Recover exact 2D connected opening regions (CCW outer polygon + nested CW hole polygons) on one exterior face."""
    # Map 2D points to node IDs; existing rim edges use canonical float32 vertex IDs (>= 0).
    coords: dict[int, tuple[float, float]] = {}
    adj: dict[int, list[tuple[int, int]]] = {}
    edge_pairs: list[tuple[int, int]] = []
    in_deg: dict[int, int] = {}
    out_deg: dict[int, int] = {}
    next_synth = -1

    def _snap_or_new(pt: tuple[float, float]) -> int:
        nonlocal next_synth
        for nid, c in coords.items():
            if abs(c[0] - pt[0]) <= 1e-4 and abs(c[1] - pt[1]) <= 1e-4:
                return nid
        nid = next_synth
        next_synth -= 1
        coords[nid] = pt
        return nid

    for u_id, v_id, p_u, p_v in directed_void_left_edges:
        if u_id == v_id:
            continue
        coords.setdefault(u_id, p_u)
        coords.setdefault(v_id, p_v)
        eid = len(edge_pairs)
        edge_pairs.append((u_id, v_id))
        adj.setdefault(u_id, []).append((v_id, eid))
        out_deg[u_id] = out_deg.get(u_id, 0) + 1
        in_deg[v_id] = in_deg.get(v_id, 0) + 1

    # Add frame complement intervals ONLY when open arcs reach dR_F (unbalanced endpoints) or an uncovered face is fluid.
    has_unbalanced = any(in_deg.get(nid, 0) != out_deg.get(nid, 0) for nid in coords)
    need_frame_close = has_unbalanced or (len(edge_pairs) == 0 and empty_face_is_fluid)
    if need_frame_close:
        frame_open_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for a, b in _complement_intervals_1d(u_lo, u_hi, frame_covered['v_lo'], tol=rim_tol):
            frame_open_segs.append(((a, v_lo), (b, v_lo)))
        for a, b in _complement_intervals_1d(v_lo, v_hi, frame_covered['u_hi'], tol=rim_tol):
            frame_open_segs.append(((u_hi, a), (u_hi, b)))
        for a, b in _complement_intervals_1d(u_lo, u_hi, frame_covered['v_hi'], tol=rim_tol):
            frame_open_segs.append(((b, v_hi), (a, v_hi)))
        for a, b in _complement_intervals_1d(v_lo, v_hi, frame_covered['u_lo'], tol=rim_tol):
            frame_open_segs.append(((u_lo, b), (u_lo, a)))

        for p_u, p_v in frame_open_segs:
            u_id = _snap_or_new(p_u)
            v_id = _snap_or_new(p_v)
            if u_id == v_id:
                continue
            eid = len(edge_pairs)
            edge_pairs.append((u_id, v_id))
            adj.setdefault(u_id, []).append((v_id, eid))

    if not edge_pairs:
        return [], True

    used = [False] * len(edge_pairs)
    loops: list[dict[str, Any]] = []
    trace_ok = True
    max_steps = len(edge_pairs) + 4

    for start_eid in range(len(edge_pairs)):
        if used[start_eid]:
            continue
        used[start_eid] = True
        start_u, cur = edge_pairs[start_eid]
        prev = start_u
        vids = [start_u, cur]
        steps_taken = 0
        closed = False
        while steps_taken < max_steps:
            steps_taken += 1
            if cur == start_u:
                closed = True
                break
            cands = [(nxt, eid) for nxt, eid in adj.get(cur, ()) if not used[eid]]
            if not cands:
                break
            if len(cands) == 1:
                best_nxt, best_eid = cands[0]
            else:
                p_prev = coords[prev]
                p_cur = coords[cur]
                theta_back = math.atan2(p_prev[1] - p_cur[1], p_prev[0] - p_cur[0])
                best_ang = math.inf
                best_nxt, best_eid = cands[0]
                for nxt, eid in cands:
                    p_nxt = coords[nxt]
                    theta_out = math.atan2(p_nxt[1] - p_cur[1], p_nxt[0] - p_cur[0])
                    cw_ang = (theta_back - theta_out) % (2.0 * math.pi)
                    if cw_ang <= 1e-12:
                        cw_ang = 2.0 * math.pi
                    if cw_ang < best_ang:
                        best_ang = cw_ang
                        best_nxt, best_eid = nxt, eid
            used[best_eid] = True
            prev = cur
            cur = best_nxt
            vids.append(cur)

        if not closed or len(vids) < 4:
            trace_ok = False
            continue
        ring_vids = vids[:-1]
        poly = [coords[nid] for nid in ring_vids]
        s_area = _signed_area_2d(poly)
        if abs(s_area) <= 1e-12:
            continue
        witness = _poly_witness_2d(poly)
        loops.append({
            'vids': ring_vids,
            'poly': poly,
            'signed_area': s_area,
            'abs_area': abs(s_area),
            'witness': witness,
            'parent': None,
            'holes': [],
        })

    # Nest loops strictly by smallest strictly enclosing parent (handles rings, islands, and nested openings).
    loops.sort(key=lambda lp: lp['abs_area'], reverse=True)
    for i, child in enumerate(loops):
        wu = np.array([child['witness'][0]], dtype=np.float64)
        wv = np.array([child['witness'][1]], dtype=np.float64)
        parent_idx: int | None = None
        for j in range(i - 1, -1, -1):
            if bool(_points_in_poly_2d(wu, wv, loops[j]['poly'])[0]):
                parent_idx = j
                break
        child['parent'] = parent_idx
        if parent_idx is not None and child['signed_area'] < 0.0 and loops[parent_idx]['signed_area'] > 0.0:
            loops[parent_idx]['holes'].append(child['poly'])

    openings: list[dict[str, Any]] = []
    for lp in loops:
        if lp['signed_area'] <= 0.0:
            continue
        outer_poly = lp['poly']
        hole_polys = lp['holes']
        area_mm2 = lp['abs_area'] - sum(_poly_area_2d(h) for h in hole_polys)
        if area_mm2 <= 1e-10:
            continue
        wit_u, wit_v = _poly_witness_2d(outer_poly, hole_polys)
        owner_port: int | None = None
        for p_idx, wu0, wu1, wv0, wv1 in win_rects:
            if wu0 - rim_tol <= wit_u <= wu1 + rim_tol and wv0 - rim_tol <= wit_v <= wv1 + rim_tol:
                owner_port = p_idx
                break
        arr = np.asarray(outer_poly, dtype=np.float64)
        openings.append({
            'port_idx': owner_port,
            'face': fname,
            'axis': axis,
            'ua': ua,
            'va': va,
            'area_mm2': float(area_mm2),
            'u_min': float(arr[:, 0].min()),
            'u_max': float(arr[:, 0].max()),
            'v_min': float(arr[:, 1].min()),
            'v_max': float(arr[:, 1].max()),
            'witness_uv': (wit_u, wit_v),
            'outer_poly': outer_poly,
            'hole_polys': hole_polys,
            'outer_vids': [vid for vid in lp['vids'] if vid >= 0],
        })
    return openings, trace_ok


def _clip_poly_3d_plane(
    poly: list[tuple[float, float, float]],
    axis: int,
    plane_val: float,
    keep_ge: bool,
    eps: float = 1e-12,
) -> list[tuple[float, float, float]]:
    """Clip a 3D convex polygon against axis >= plane_val (keep_ge=True) or axis <= plane_val with canonical intersections."""
    n = len(poly)
    if n < 3:
        return []
    out: list[tuple[float, float, float]] = []

    def _inside(p: tuple[float, float, float]) -> bool:
        return (p[axis] >= plane_val - eps) if keep_ge else (p[axis] <= plane_val + eps)

    def _intersect(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
        # Canonicalize endpoint order by axis coordinate so shared clipped vertices are bit-identical across triangles.
        lo, hi = (a, b) if a[axis] <= b[axis] else (b, a)
        denom = hi[axis] - lo[axis]
        if abs(denom) <= 1e-18:
            pt = [lo[0], lo[1], lo[2]]
            pt[axis] = plane_val
            return (pt[0], pt[1], pt[2])
        t = (plane_val - lo[axis]) / denom
        t = max(0.0, min(1.0, t))
        pt = [lo[0] + t * (hi[0] - lo[0]), lo[1] + t * (hi[1] - lo[1]), lo[2] + t * (hi[2] - lo[2])]
        pt[axis] = plane_val
        return (pt[0], pt[1], pt[2])

    prev = poly[-1]
    prev_in = _inside(prev)
    for curr in poly:
        curr_in = _inside(curr)
        if curr_in:
            if not prev_in:
                out.append(_intersect(prev, curr))
            out.append(curr)
        elif prev_in:
            out.append(_intersect(prev, curr))
        prev = curr
        prev_in = curr_in

    dedup: list[tuple[float, float, float]] = []
    for p in out:
        if not dedup or (
            abs(p[0] - dedup[-1][0]) > 1e-11
            or abs(p[1] - dedup[-1][1]) > 1e-11
            or abs(p[2] - dedup[-1][2]) > 1e-11
        ):
            dedup.append(p)
    if len(dedup) >= 2 and (
        abs(dedup[0][0] - dedup[-1][0]) <= 1e-11
        and abs(dedup[0][1] - dedup[-1][1]) <= 1e-11
        and abs(dedup[0][2] - dedup[-1][2]) <= 1e-11
    ):
        dedup.pop()
    return dedup if len(dedup) >= 3 else []


def _clip_tri_3d_box(
    tri: np.ndarray,
    origin_mm: list[float],
    upper_mm: list[float],
) -> list[tuple[float, float, float]]:
    poly: list[tuple[float, float, float]] = [
        (float(tri[0, 0]), float(tri[0, 1]), float(tri[0, 2])),
        (float(tri[1, 0]), float(tri[1, 1]), float(tri[1, 2])),
        (float(tri[2, 0]), float(tri[2, 1]), float(tri[2, 2])),
    ]
    for ax in range(3):
        poly = _clip_poly_3d_plane(poly, ax, origin_mm[ax], True)
        if not poly:
            return []
        poly = _clip_poly_3d_plane(poly, ax, upper_mm[ax], False)
        if not poly:
            return []
    return poly


def _poly_area_3d(poly: list[tuple[float, float, float]]) -> float:
    if len(poly) < 3:
        return 0.0
    p0 = np.asarray(poly[0], dtype=np.float64)
    acc = np.zeros(3, dtype=np.float64)
    for i in range(1, len(poly) - 1):
        v1 = np.asarray(poly[i], dtype=np.float64) - p0
        v2 = np.asarray(poly[i + 1], dtype=np.float64) - p0
        acc += np.cross(v1, v2)
    return float(0.5 * np.linalg.norm(acc))


def _audit_box_clipped_topology_and_openings(
    verts: np.ndarray,
    faces: np.ndarray,
    uniq_pts: np.ndarray,
    origin_mm: list[float],
    upper_mm: list[float],
    face_specs: list[tuple[str, int, float, float, int, int, int]],
    win_rects_by_face: dict[str, list[tuple[int, float, float, float, float]]],
    frame_covered_by_face: dict[str, dict[str, list[tuple[float, float]]]],
    plane_tol: float,
    rim_tol: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int], list[str]]:
    """Clip interior triangles strictly to nominal open OuterBox B^o, merge ONLY along positive-length interior edges,
    and recover exact 2D port openings directly from T_inner cap B boundary edges (handles inward/outward bevels & bosses).
    """
    tri_count = len(verts)
    on_box_plane = np.zeros(tri_count, dtype=bool)
    for _, axis, fcoord, _, _, _, _ in face_specs:
        on_box_plane |= np.all(np.abs(verts[:, :, axis] - fcoord) <= plane_tol, axis=1)

    unauth_rim_counts: dict[str, int] = {spec[0]: 0 for spec in face_specs}
    cand_ids = np.flatnonzero(~on_box_plane)
    if cand_ids.size == 0:
        return (
            {
                'passed': False,
                'inner_triangles': 0,
                'component_count': 0,
                'component_port_masks': [],
                'a_through_components': 0,
                'b_through_components': 0,
                'reasons': ['STL has zero interior wall triangles inside nominal OuterBox'],
            },
            [],
            unauth_rim_counts,
            [],
        )

    c_verts = verts[cand_ids]
    c_min = c_verts.min(axis=1)
    c_max = c_verts.max(axis=1)
    outside = (
        (c_max[:, 0] <= origin_mm[0] + plane_tol) | (c_min[:, 0] >= upper_mm[0] - plane_tol)
        | (c_max[:, 1] <= origin_mm[1] + plane_tol) | (c_min[:, 1] >= upper_mm[1] - plane_tol)
        | (c_max[:, 2] <= origin_mm[2] + plane_tol) | (c_min[:, 2] >= upper_mm[2] - plane_tol)
    )
    wholly_in = (
        (~outside)
        & (c_min[:, 0] >= origin_mm[0] - plane_tol) & (c_max[:, 0] <= upper_mm[0] + plane_tol)
        & (c_min[:, 1] >= origin_mm[1] - plane_tol) & (c_max[:, 1] <= upper_mm[1] + plane_tol)
        & (c_min[:, 2] >= origin_mm[2] - plane_tol) & (c_max[:, 2] <= upper_mm[2] + plane_tol)
    )
    straddling = (~outside) & (~wholly_in)

    face_void_left_edges: dict[str, list[tuple[int, int, tuple[float, float], tuple[float, float]]]] = {
        spec[0]: [] for spec in face_specs
    }

    def _classify_face_edge(
        poly_id: int,
        va_id: int,
        vb_id: int,
        pa: tuple[float, float, float],
        pb: tuple[float, float, float],
        poly_masks: list[int],
    ) -> bool:
        """If edge (pa, pb) lies on a nominal box face, record its fluid-left 2D half-edge and port mask bit; return True."""
        matched_faces: list[tuple[str, int, float, float, int, int, int]] = []
        for spec in face_specs:
            ax, fcoord = spec[1], spec[2]
            if abs(pa[ax] - fcoord) <= plane_tol and abs(pb[ax] - fcoord) <= plane_tol:
                matched_faces.append(spec)
        if not matched_faces:
            return False
        # Edges lying on 2+ faces lie along an OuterBox corner ridge (frame edge), not an interior opening rim.
        if len(matched_faces) > 1:
            return True
        fname, _ax, _fc, _ns, ua, va, tri_2d_sign = matched_faces[0]
        u_lo, u_hi = origin_mm[ua], upper_mm[ua]
        v_lo, v_hi = origin_mm[va], upper_mm[va]
        pa_u, pa_v = pa[ua], pa[va]
        pb_u, pb_v = pb[ua], pb[va]
        if (
            (abs(pa_u - u_lo) <= rim_tol and abs(pb_u - u_lo) <= rim_tol)
            or (abs(pa_u - u_hi) <= rim_tol and abs(pb_u - u_hi) <= rim_tol)
            or (abs(pa_v - v_lo) <= rim_tol and abs(pb_v - v_lo) <= rim_tol)
            or (abs(pa_v - v_hi) <= rim_tol and abs(pb_v - v_hi) <= rim_tol)
        ):
            return True
        # From (n_F x (b - a)) . n_i > 0: (a -> b) has FLUID on LEFT when tri_2d_sign > 0, else (b -> a).
        if tri_2d_sign > 0:
            face_void_left_edges[fname].append((va_id, vb_id, (pa_u, pa_v), (pb_u, pb_v)))
        else:
            face_void_left_edges[fname].append((vb_id, va_id, (pb_u, pb_v), (pa_u, pa_v)))
        owner_port: int | None = None
        for p_idx, wu0, wu1, wv0, wv1 in win_rects_by_face[fname]:
            if (
                wu0 - rim_tol <= pa_u <= wu1 + rim_tol
                and wu0 - rim_tol <= pb_u <= wu1 + rim_tol
                and wv0 - rim_tol <= pa_v <= wv1 + rim_tol
                and wv0 - rim_tol <= pb_v <= wv1 + rim_tol
            ):
                owner_port = p_idx
                break
        if owner_port is None:
            unauth_rim_counts[fname] += 1
        poly_masks[poly_id] |= 1 << (owner_port if owner_port is not None else 4)
        return True

    # Group 1 (fast vectorized path): interior triangles wholly inside nominal OuterBox B.
    in_tri_ids = cand_ids[wholly_in]
    f_in = faces[in_tri_ids]
    n_in = len(f_in)
    poly_masks: list[int] = [0] * n_in

    int_u_list: list[np.ndarray] = []
    int_v_list: list[np.ndarray] = []
    int_p_list: list[np.ndarray] = []

    if n_in > 0:
        e_va = np.concatenate((f_in[:, 0], f_in[:, 1], f_in[:, 2]))
        e_vb = np.concatenate((f_in[:, 1], f_in[:, 2], f_in[:, 0]))
        e_pid = np.tile(np.arange(n_in, dtype=np.intp), 3)
        pa_all = uniq_pts[e_va]
        pb_all = uniq_pts[e_vb]
        on_any_face = np.zeros(len(e_va), dtype=bool)
        for _, ax, fcoord, _, _, _, _ in face_specs:
            on_any_face |= (np.abs(pa_all[:, ax] - fcoord) <= plane_tol) & (np.abs(pb_all[:, ax] - fcoord) <= plane_tol)

        strict_in = ~on_any_face
        if np.any(strict_in):
            sva = e_va[strict_in]
            svb = e_vb[strict_in]
            int_u_list.append(np.minimum(sva, svb).astype(np.int64))
            int_v_list.append(np.maximum(sva, svb).astype(np.int64))
            int_p_list.append(e_pid[strict_in])

        for idx in np.flatnonzero(on_any_face).tolist():
            va_id = int(e_va[idx])
            vb_id = int(e_vb[idx])
            pa_t = (float(pa_all[idx, 0]), float(pa_all[idx, 1]), float(pa_all[idx, 2]))
            pb_t = (float(pb_all[idx, 0]), float(pb_all[idx, 1]), float(pb_all[idx, 2]))
            _classify_face_edge(int(e_pid[idx]), va_id, vb_id, pa_t, pb_t, poly_masks)

    # Group 2 (exact 3D box clipping): triangles straddling any nominal OuterBox boundary plane.
    clip_vid_map: dict[tuple[int, int, int], int] = {}
    next_clip_vid = -1
    extra_u: list[int] = []
    extra_v: list[int] = []
    extra_p: list[int] = []

    for tri_idx in cand_ids[straddling].tolist():
        poly3 = _clip_tri_3d_box(verts[tri_idx], origin_mm, upper_mm)
        if not poly3 or _poly_area_3d(poly3) <= 1e-12:
            continue
        cx = sum(p[0] for p in poly3) / len(poly3)
        cy = sum(p[1] for p in poly3) / len(poly3)
        cz = sum(p[2] for p in poly3) / len(poly3)
        if not (
            origin_mm[0] + plane_tol < cx < upper_mm[0] - plane_tol
            and origin_mm[1] + plane_tol < cy < upper_mm[1] - plane_tol
            and origin_mm[2] + plane_tol < cz < upper_mm[2] - plane_tol
        ):
            continue
        pid = len(poly_masks)
        poly_masks.append(0)
        orig_vids = (int(faces[tri_idx, 0]), int(faces[tri_idx, 1]), int(faces[tri_idx, 2]))
        orig_pts = (uniq_pts[orig_vids[0]], uniq_pts[orig_vids[1]], uniq_pts[orig_vids[2]])
        pvids: list[int] = []
        for p in poly3:
            matched: int | None = None
            for ov, op in zip(orig_vids, orig_pts, strict=True):
                if abs(p[0] - op[0]) <= 1e-9 and abs(p[1] - op[1]) <= 1e-9 and abs(p[2] - op[2]) <= 1e-9:
                    matched = ov
                    break
            if matched is None:
                qkey = (round(p[0] * 1e9), round(p[1] * 1e9), round(p[2] * 1e9))
                matched = clip_vid_map.get(qkey)
                if matched is None:
                    matched = next_clip_vid
                    next_clip_vid -= 1
                    clip_vid_map[qkey] = matched
            pvids.append(matched)

        m_len = len(poly3)
        for j in range(m_len):
            jn = (j + 1) % m_len
            va_id, vb_id = pvids[j], pvids[jn]
            if va_id == vb_id:
                continue
            if not _classify_face_edge(pid, va_id, vb_id, poly3[j], poly3[jn], poly_masks):
                extra_u.append(va_id if va_id < vb_id else vb_id)
                extra_v.append(vb_id if va_id < vb_id else va_id)
                extra_p.append(pid)

    if extra_u:
        int_u_list.append(np.asarray(extra_u, dtype=np.int64))
        int_v_list.append(np.asarray(extra_v, dtype=np.int64))
        int_p_list.append(np.asarray(extra_p, dtype=np.intp))

    n_polys = len(poly_masks)
    if n_polys == 0:
        return (
            {
                'passed': False,
                'inner_triangles': 0,
                'component_count': 0,
                'component_port_masks': [],
                'a_through_components': 0,
                'b_through_components': 0,
                'reasons': ['STL has zero interior wall triangles inside nominal OuterBox'],
            },
            [],
            unauth_rim_counts,
            [],
        )

    parent = list(range(n_polys))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    if int_u_list:
        all_u = np.concatenate(int_u_list)
        all_v = np.concatenate(int_v_list)
        all_p = np.concatenate(int_p_list)
        order = np.lexsort((all_v, all_u))
        u_s = all_u[order]
        v_s = all_v[order]
        p_s = all_p[order]
        same = np.zeros(len(u_s), dtype=bool)
        same[1:] = (u_s[1:] == u_s[:-1]) & (v_s[1:] == v_s[:-1])
        for idx in np.flatnonzero(same).tolist():
            _union(int(p_s[idx - 1]), int(p_s[idx]))

    comp_tris: dict[int, int] = {}
    comp_mask: dict[int, int] = {}
    for pid in range(n_polys):
        r = _find(pid)
        comp_tris[r] = comp_tris.get(r, 0) + 1
        comp_mask[r] = comp_mask.get(r, 0) | poly_masks[pid]

    topo_reasons: list[str] = []
    masks_sorted = sorted((comp_mask[r], comp_tris[r]) for r in comp_tris)
    a_through = 0
    b_through = 0
    for r, n_t in comp_tris.items():
        m = comp_mask[r]
        if m == 0:
            topo_reasons.append(f'STL interior surface has closed internal void pocket ({n_t} polygons, touches no exterior port)')
        elif m & (1 << 4):
            topo_reasons.append(f'STL interior surface component touches unauthorized exterior opening ({n_t} polygons, mask={m})')
        elif (m & 0b0011) != 0 and (m & 0b1100) != 0:
            topo_reasons.append(f'STL interior surface bridges A-side and B-side ports (cross-flow leak, mask={m}, {n_t} polygons)')
        elif m == 0b0011:
            a_through += 1
        elif m == 0b1100:
            b_through += 1
        else:
            topo_reasons.append(
                f'STL interior surface has single-port blind cavity/branch (port_mask={m}, {n_t} polygons)'
            )

    if a_through != 1:
        topo_reasons.append(f'STL interior surface requires 1 through-connected A channel component, found {a_through}')
    if b_through != 1:
        topo_reasons.append(f'STL interior surface requires 1 through-connected B channel component, found {b_through}')

    # Extract exact 2D port openings directly from box-clipped T_inner cap B boundary edges (splits bevel/boss touch lines).
    all_openings: list[dict[str, Any]] = []
    trace_reasons: list[str] = []
    for fname, axis, fcoord, n_sign, ua, va, _sign in face_specs:
        u_lo, u_hi = origin_mm[ua], upper_mm[ua]
        v_lo, v_hi = origin_mm[va], upper_mm[va]
        empty_fluid = False
        if not face_void_left_edges[fname]:
            fc_cov = frame_covered_by_face[fname]
            has_frame_gap = bool(
                _complement_intervals_1d(u_lo, u_hi, fc_cov['v_lo'], tol=rim_tol)
                or _complement_intervals_1d(v_lo, v_hi, fc_cov['u_hi'], tol=rim_tol)
                or _complement_intervals_1d(u_lo, u_hi, fc_cov['v_hi'], tol=rim_tol)
                or _complement_intervals_1d(v_lo, v_hi, fc_cov['u_lo'], tol=rim_tol)
            )
            if has_frame_gap:
                # Single 1x1x1 point-in-solid probe just inside nominal face distinguishes solid outward slab from open face.
                probe_pt = [0.0, 0.0, 0.0]
                probe_pt[axis] = fcoord - n_sign * min(1e-4, 0.01 * (upper_mm[axis] - origin_mm[axis]))
                probe_pt[ua] = 0.5 * (u_lo + u_hi)
                probe_pt[va] = 0.5 * (v_lo + v_hi)
                eps_p = 1e-6
                p_metal = _voxelize_verts(
                    verts,
                    [probe_pt[0] - eps_p, probe_pt[1] - eps_p, probe_pt[2] - eps_p],
                    [probe_pt[0] + eps_p, probe_pt[1] + eps_p, probe_pt[2] + eps_p],
                    (1, 1, 1),
                )
                empty_fluid = not bool(p_metal[0, 0, 0])
        face_ops, trace_ok = _extract_face_openings_2d(
            face_void_left_edges[fname],
            frame_covered_by_face[fname],
            u_lo, u_hi, v_lo, v_hi,
            win_rects_by_face[fname],
            fname, axis, ua, va, rim_tol,
            empty_face_is_fluid=empty_fluid,
        )
        if not trace_ok:
            trace_reasons.append(f'exterior face {fname} has non-closed or degenerate opening boundary loops')
        all_openings.extend(face_ops)

    return (
        {
            'passed': len(topo_reasons) == 0,
            'inner_triangles': n_polys,
            'component_count': len(comp_tris),
            'component_port_masks': [{'port_mask': m, 'triangles': nt} for m, nt in masks_sorted],
            'a_through_components': a_through,
            'b_through_components': b_through,
            'reasons': topo_reasons,
        },
        all_openings,
        unauth_rim_counts,
        trace_reasons,
    )


def _audit_exterior_faces_2d(
    verts: np.ndarray,
    raw_verts_f32: np.ndarray,
    origin_mm: list[float],
    upper_mm: list[float],
    ordered_ports: list[dict[str, Any]],
) -> tuple[np.ndarray, dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Audit all 6 nominal OuterBox faces via exact 2D rim-edge containment, polygon clipping,
    and box-clipped 3D interior surface topology + opening recovery.
    """
    tri_count = len(verts)
    outer_skin_mask = np.zeros(tri_count, dtype=bool)
    v0, v1, v2 = verts[:, 0], verts[:, 1], verts[:, 2]
    cross = np.cross(v1 - v0, v2 - v0)
    n_len = np.linalg.norm(cross, axis=1)

    # Canonical bit-exact float32 vertex IDs so boundary edges match without tolerance welding.
    rv = np.array(raw_verts_f32.reshape(-1, 3), dtype='<f4', copy=True)
    rv[rv == 0.0] = 0.0
    raw_bytes = np.ascontiguousarray(rv).view(np.dtype((np.void, 12))).ravel()
    _, uniq_idx, inverse = np.unique(raw_bytes, return_index=True, return_inverse=True)
    uniq_pts = rv[uniq_idx].astype(np.float64)
    faces = inverse.reshape(tri_count, 3)

    plane_tol = 2e-5
    rim_tol = 1e-4
    # (fname, axis, fcoord, n_sign, ua, va, tri_2d_ccw_sign: +1 if e_ua x e_va == n_sign * e_axis else -1)
    face_specs = [
        ('x_min', 0, origin_mm[0], -1.0, 1, 2, -1),
        ('x_max', 0, upper_mm[0], 1.0, 1, 2, 1),
        ('y_min', 1, origin_mm[1], -1.0, 0, 2, 1),
        ('y_max', 1, upper_mm[1], 1.0, 0, 2, -1),
        ('z_min', 2, origin_mm[2], -1.0, 0, 1, -1),
        ('z_max', 2, upper_mm[2], 1.0, 0, 1, 1),
    ]
    ports_by_face: dict[str, list[tuple[int, dict[str, Any]]]] = {spec[0]: [] for spec in face_specs}
    for p_idx, port in enumerate(ordered_ports):
        ports_by_face[port['face']].append((p_idx, port))

    port_open_areas = [0.0, 0.0, 0.0, 0.0]
    unauth_areas: dict[str, float] = {}
    unauth_rim_counts: dict[str, int] = {}
    win_rects_by_face: dict[str, list[tuple[int, float, float, float, float]]] = {}
    frame_covered_by_face: dict[str, dict[str, list[tuple[float, float]]]] = {}
    reasons: list[str] = []

    for fname, axis, fcoord, n_sign, ua, va, _tri_2d_sign in face_specs:
        on_plane = np.all(np.abs(verts[:, :, axis] - fcoord) <= plane_tol, axis=1)
        outward = (n_len > 1e-18) & ((cross[:, axis] * n_sign) > 0.9999 * n_len)
        fmask = on_plane & outward
        outer_skin_mask |= fmask

        u_lo, u_hi = origin_mm[ua], upper_mm[ua]
        v_lo, v_hi = origin_mm[va], upper_mm[va]
        f_ids = np.flatnonzero(fmask)
        f_ports = ports_by_face[fname]
        win_rects = [
            (p_idx, float(p['ranges_mm'][ua][0]), float(p['ranges_mm'][ua][1]), float(p['ranges_mm'][va][0]), float(p['ranges_mm'][va][1]))
            for p_idx, p in f_ports
        ]
        win_rects_by_face[fname] = win_rects
        frame_covered: dict[str, list[tuple[float, float]]] = {'u_lo': [], 'u_hi': [], 'v_lo': [], 'v_hi': []}
        frame_covered_by_face[fname] = frame_covered

        if f_ids.size > 0:
            tris_2d = verts[f_ids][:, :, [ua, va]]  # (M, 3, 2)
            # Track outer-perimeter frame edges of coplanar skin triangles along dR_F.
            f_faces = faces[f_ids]
            edges = np.vstack((f_faces[:, [0, 1]], f_faces[:, [1, 2]], f_faces[:, [2, 0]]))
            e_tri = np.tile(np.arange(len(f_ids), dtype=np.intp), 3)
            e_loc = np.repeat(np.array([0, 1, 2], dtype=np.intp), len(f_ids))
            u_edges = np.sort(edges, axis=1)
            order = np.lexsort((u_edges[:, 1], u_edges[:, 0]))
            u_sorted = u_edges[order]
            same_prev = np.zeros(len(u_sorted), dtype=bool)
            same_prev[1:] = np.all(u_sorted[1:] == u_sorted[:-1], axis=1)
            starts = np.flatnonzero(~same_prev)
            ends = np.append(starts[1:], len(u_sorted))
            counts_e = ends - starts
            bnd_idx = order[starts[counts_e == 1]]

            for b in bnd_idx.tolist():
                tk = int(e_tri[b])
                c0 = int(e_loc[b])
                c1 = (c0 + 1) % 3
                pa_u, pa_v = float(tris_2d[tk, c0, 0]), float(tris_2d[tk, c0, 1])
                pb_u, pb_v = float(tris_2d[tk, c1, 0]), float(tris_2d[tk, c1, 1])
                if abs(pa_u - u_lo) <= rim_tol and abs(pb_u - u_lo) <= rim_tol:
                    frame_covered['u_lo'].append((pa_v, pb_v))
                elif abs(pa_u - u_hi) <= rim_tol and abs(pb_u - u_hi) <= rim_tol:
                    frame_covered['u_hi'].append((pa_v, pb_v))
                elif abs(pa_v - v_lo) <= rim_tol and abs(pb_v - v_lo) <= rim_tol:
                    frame_covered['v_lo'].append((pa_u, pb_u))
                elif abs(pa_v - v_hi) <= rim_tol and abs(pb_v - v_hi) <= rim_tol:
                    frame_covered['v_hi'].append((pa_u, pb_u))

    inner_topo, all_openings, unauth_rim_counts, trace_reasons = _audit_box_clipped_topology_and_openings(
        verts, faces, uniq_pts, origin_mm, upper_mm, face_specs,
        win_rects_by_face, frame_covered_by_face, plane_tol, rim_tol,
    )
    reasons.extend(trace_reasons)

    # Evaluate port opening areas & unauthorized fluid openings strictly from box-clipped real fluid openings (never solid bosses!).
    openings_by_face: dict[str, list[dict[str, Any]]] = {spec[0]: [] for spec in face_specs}
    for op in all_openings:
        openings_by_face[op['face']].append(op)
        if op['port_idx'] is None:
            reasons.append(
                f'exterior face {op["face"]} has fluid opening outside allowed port windows '
                f'(area={op["area_mm2"]:.6g} mm2)'
            )

    opening_counts = [0, 0, 0, 0]
    for fname, _axis, _fcoord, _n_sign, ua, va, _tri_2d_sign in face_specs:
        u_lo, u_hi = origin_mm[ua], upper_mm[ua]
        v_lo, v_hi = origin_mm[va], upper_mm[va]
        face_area = (u_hi - u_lo) * (v_hi - v_lo)
        area_tol = max(1e-4, 1e-5 * face_area)
        win_rects = win_rects_by_face[fname]
        face_ops = openings_by_face[fname]

        if unauth_rim_counts[fname] > 0:
            reasons.append(
                f'exterior face {fname} has {unauth_rim_counts[fname]} fluid opening rim edges outside allowed port windows'
            )

        total_open_area = sum(float(op['area_mm2']) for op in face_ops)
        allowed_open_area = 0.0
        for p_idx, wu0, wu1, wv0, wv1 in win_rects:
            p_area = sum(_opening_rect_overlap_area_2d(op, wu0, wu1, wv0, wv1) for op in face_ops)
            p_cnt = sum(1 for op in face_ops if op['port_idx'] == p_idx)
            port_open_areas[p_idx] = p_area
            opening_counts[p_idx] = p_cnt
            allowed_open_area += p_area
            if p_cnt == 0 or p_area <= 1e-4:
                reasons.append(
                    f'port_{p_idx} ({fname}) has zero or sub-threshold open area on exterior face '
                    f'({p_area:.6g} mm2, openings={p_cnt})'
                )

        unauth_a = max(0.0, total_open_area - allowed_open_area)
        unauth_areas[fname] = unauth_a
        if unauth_a > area_tol:
            reasons.append(
                f'exterior face {fname} has unauthorized fluid opening area {unauth_a:.6g} mm2 (limit {area_tol:.6g})'
            )

    return outer_skin_mask, {
        'passed': len(reasons) == 0,
        'outer_skin_triangles': int(np.count_nonzero(outer_skin_mask)),
        'port_open_areas_mm2': port_open_areas,
        'port_opening_counts': opening_counts,
        'unauthorized_open_areas_mm2': unauth_areas,
        'unauthorized_rim_edges': unauth_rim_counts,
        'reasons': reasons,
    }, inner_topo, all_openings


def _mark_stl_surface_voxels(
    verts: np.ndarray,
    origin_mm: list[float],
    upper_mm: list[float],
    shape: tuple[int, int, int],
) -> np.ndarray:
    """Mark every voxel whose box intersects any non-outer-skin STL triangle via exact 13-axis SAT.

    Callers pass only triangles excluded from the strictly coplanar outward OuterBox skin,
    so NO exterior blind inset slab is needed and every interior/recessed triangle is caught.
    """
    nx, ny, nz = shape
    steps = [(upper_mm[d] - origin_mm[d]) / shape[d] for d in range(3)]
    max_step = max(steps)
    pad = 1e-9 * max_step

    lo_edges: list[np.ndarray] = []
    hi_edges: list[np.ndarray] = []
    eff_domain_lo = [0.0, 0.0, 0.0]
    eff_domain_hi = [0.0, 0.0, 0.0]
    for d in range(3):
        n_d = shape[d]
        step_d = steps[d]
        lo = origin_mm[d] + np.arange(n_d, dtype=np.float64) * step_d - pad
        hi = origin_mm[d] + (np.arange(n_d, dtype=np.float64) + 1.0) * step_d + pad
        lo_edges.append(lo)
        hi_edges.append(hi)
        eff_domain_lo[d] = float(lo[0])
        eff_domain_hi[d] = float(hi[-1])

    hit = np.zeros(shape, dtype=bool)
    if len(verts) == 0:
        return hit

    tmin = verts.min(axis=1)
    tmax = verts.max(axis=1)
    in_dom = (
        (tmax[:, 0] >= eff_domain_lo[0]) & (tmin[:, 0] <= eff_domain_hi[0])
        & (tmax[:, 1] >= eff_domain_lo[1]) & (tmin[:, 1] <= eff_domain_hi[1])
        & (tmax[:, 2] >= eff_domain_lo[2]) & (tmin[:, 2] <= eff_domain_hi[2])
    )
    active_ids = np.flatnonzero(in_dom)
    if active_ids.size == 0:
        return hit

    a_verts = verts[active_ids]
    a_tmin = tmin[active_ids]
    a_tmax = tmax[active_ids]

    ix0 = np.clip(np.floor((a_tmin[:, 0] - origin_mm[0] - pad) / steps[0]).astype(np.intp), 0, nx - 1)
    ix1 = np.clip(np.floor((a_tmax[:, 0] - origin_mm[0] + pad) / steps[0]).astype(np.intp), 0, nx - 1)
    iy0 = np.clip(np.floor((a_tmin[:, 1] - origin_mm[1] - pad) / steps[1]).astype(np.intp), 0, ny - 1)
    iy1 = np.clip(np.floor((a_tmax[:, 1] - origin_mm[1] + pad) / steps[1]).astype(np.intp), 0, ny - 1)
    iz0 = np.clip(np.floor((a_tmin[:, 2] - origin_mm[2] - pad) / steps[2]).astype(np.intp), 0, nz - 1)
    iz1 = np.clip(np.floor((a_tmax[:, 2] - origin_mm[2] + pad) / steps[2]).astype(np.intp), 0, nz - 1)

    # Fast vectorized path for triangles lying inside a single voxel.
    single = (ix0 == ix1) & (iy0 == iy1) & (iz0 == iz1)
    if np.any(single):
        sx = ix0[single]
        sy = iy0[single]
        sz = iz0[single]
        stmin = a_tmin[single]
        stmax = a_tmax[single]
        ok = (
            (stmax[:, 0] >= lo_edges[0][sx]) & (stmin[:, 0] <= hi_edges[0][sx])
            & (stmax[:, 1] >= lo_edges[1][sy]) & (stmin[:, 1] <= hi_edges[1][sy])
            & (stmax[:, 2] >= lo_edges[2][sz]) & (stmin[:, 2] <= hi_edges[2][sz])
        )
        hit[sx[ok], sy[ok], sz[ok]] = True

    # Exact 13-axis Akenine-Möller SAT for triangles spanning multiple voxels.
    cx_all = [0.5 * (lo_edges[d] + hi_edges[d]) for d in range(3)]
    ex_all = [0.5 * (hi_edges[d] - lo_edges[d]) for d in range(3)]
    multi_ids = np.flatnonzero(~single)
    for idx in multi_ids.tolist():
        x0, x1 = int(ix0[idx]), int(ix1[idx])
        y0, y1 = int(iy0[idx]), int(iy1[idx])
        z0, z1 = int(iz0[idx]), int(iz1[idx])
        v0, v1, v2 = a_verts[idx, 0], a_verts[idx, 1], a_verts[idx, 2]
        t_lo, t_hi = a_tmin[idx], a_tmax[idx]

        # Narrow voxel slice against exact inset bounds on outer boundary layers.
        while x0 <= x1 and t_hi[0] < lo_edges[0][x0]:
            x0 += 1
        while x0 <= x1 and t_lo[0] > hi_edges[0][x1]:
            x1 -= 1
        while y0 <= y1 and t_hi[1] < lo_edges[1][y0]:
            y0 += 1
        while y0 <= y1 and t_lo[1] > hi_edges[1][y1]:
            y1 -= 1
        while z0 <= z1 and t_hi[2] < lo_edges[2][z0]:
            z0 += 1
        while z0 <= z1 and t_lo[2] > hi_edges[2][z1]:
            z1 -= 1
        if x0 > x1 or y0 > y1 or z0 > z1:
            continue

        sub_hit = hit[x0 : x1 + 1, y0 : y1 + 1, z0 : z1 + 1]
        if np.all(sub_hit):
            continue

        ux, uy, uz = np.nonzero(~sub_hit)
        gx_i = ux + x0
        gy_i = uy + y0
        gz_i = uz + z0

        cx = cx_all[0][gx_i]
        cy = cx_all[1][gy_i]
        cz = cx_all[2][gz_i]
        ex = ex_all[0][gx_i]
        ey = ex_all[1][gy_i]
        ez = ex_all[2][gz_i]

        u0x, u0y, u0z = v0[0] - cx, v0[1] - cy, v0[2] - cz
        u1x, u1y, u1z = v1[0] - cx, v1[1] - cy, v1[2] - cz
        u2x, u2y, u2z = v2[0] - cx, v2[1] - cy, v2[2] - cz

        f0 = v1 - v0
        f1 = v2 - v1
        f2 = v0 - v2
        n = np.cross(f0, f1)
        n_norm = float(np.linalg.norm(n))

        # Axis 4: triangle plane normal.
        tol_n = 1e-11 * max(n_norm * max_step, 1e-12)
        d_plane = n[0] * u0x + n[1] * u0y + n[2] * u0z
        r_plane = abs(n[0]) * ex + abs(n[1]) * ey + abs(n[2]) * ez + tol_n
        alive = np.abs(d_plane) <= r_plane
        if not np.any(alive):
            continue

        # Axes 5-13: nine cross products of box basis axes with triangle edges.
        for f in (f0, f1, f2):
            fx, fy, fz = float(f[0]), float(f[1]), float(f[2])
            f_scale = math.sqrt(fx * fx + fy * fy + fz * fz)
            tol_e = 1e-11 * max(f_scale * max_step, 1e-12)
            # e_x x f = (0, -fz, fy)
            if fy != 0.0 or fz != 0.0:
                p0 = -fz * u0y + fy * u0z
                p1 = -fz * u1y + fy * u1z
                p2 = -fz * u2y + fy * u2z
                rad = abs(fz) * ey + abs(fy) * ez + tol_e
                alive &= (np.minimum(np.minimum(p0, p1), p2) <= rad) & (np.maximum(np.maximum(p0, p1), p2) >= -rad)
                if not np.any(alive):
                    break
            # e_y x f = (fz, 0, -fx)
            if fx != 0.0 or fz != 0.0:
                p0 = fz * u0x - fx * u0z
                p1 = fz * u1x - fx * u1z
                p2 = fz * u2x - fx * u2z
                rad = abs(fz) * ex + abs(fx) * ez + tol_e
                alive &= (np.minimum(np.minimum(p0, p1), p2) <= rad) & (np.maximum(np.maximum(p0, p1), p2) >= -rad)
                if not np.any(alive):
                    break
            # e_z x f = (-fy, fx, 0)
            if fx != 0.0 or fy != 0.0:
                p0 = -fy * u0x + fx * u0y
                p1 = -fy * u1x + fx * u1y
                p2 = -fy * u2x + fx * u2y
                rad = abs(fy) * ex + abs(fx) * ey + tol_e
                alive &= (np.minimum(np.minimum(p0, p1), p2) <= rad) & (np.maximum(np.maximum(p0, p1), p2) >= -rad)
                if not np.any(alive):
                    break
        if np.any(alive):
            sub_hit[ux[alive], uy[alive], uz[alive]] = True

    return hit


def _extract_bridge_voxels(
    possible_void: np.ndarray,
    surface_hit: np.ndarray,
    s1_mark: np.ndarray,
    s2_mark: np.ndarray,
    struct6: np.ndarray,
) -> np.ndarray:
    """Isolate the exact minimal uncertain bridge voxels separating s1_mark from s2_mark."""
    rest = possible_void & (~s1_mark) & (~s2_mark)
    dil_s1 = ndi.binary_dilation(s1_mark, structure=struct6)
    dil_s2 = ndi.binary_dilation(s2_mark, structure=struct6)
    skin1 = rest & dil_s1
    skin2 = rest & dil_s2
    dil_skin1 = ndi.binary_dilation(skin1, structure=struct6)
    dil_skin2 = ndi.binary_dilation(skin2, structure=struct6)

    direct = (
        (s1_mark & s2_mark)
        | (s1_mark & dil_s2)
        | (s2_mark & dil_s1)
        | (skin1 & skin2)
        | (skin1 & dil_skin2)
        | (skin2 & dil_skin1)
    ) & possible_void

    inner_rest = rest & (~skin1) & (~skin2)
    mid_bridge = np.zeros_like(possible_void)
    if np.any(inner_rest):
        lbl, cnt = ndi.label(inner_rest, struct6)
        side1_touch = dil_s1 | dil_skin1
        side2_touch = dil_s2 | dil_skin2
        c1 = np.unique(lbl[side1_touch & inner_rest])
        c2 = np.unique(lbl[side2_touch & inner_rest])
        both = np.intersect1d(c1[c1 > 0], c2[c2 > 0])
        if both.size:
            mid_bridge = np.isin(lbl, both)

    bridge = direct | mid_bridge
    if np.any(mid_bridge):
        dil_mid = ndi.binary_dilation(mid_bridge, structure=struct6)
        bridge |= (skin1 | skin2 | ((s1_mark | s2_mark) & surface_hit)) & dil_mid
    return bridge


def _subgrid_port_and_ext_masks(
    ordered_ports: list[dict[str, Any]],
    sub_origin: list[float],
    sub_upper: list[float],
    sub_shape: tuple[int, int, int],
    global_origin: list[float],
    global_upper: list[float],
    *,
    mode: str = 'overlap',
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Build exact subgrid face masks for A ports, B ports, and unauthorized global exterior.

    mode='overlap' selects every outer-face voxel with strictly positive 2D area overlap with W_p
    (conservative upper bound for isolation); mode='strict' requires the entire outer-face voxel
    footprint to lie inside W_p (conservative lower bound for guaranteed port opening).
    """
    sub_steps = [(sub_upper[d] - sub_origin[d]) / sub_shape[d] for d in range(3)]
    lo_1d = [sub_origin[d] + np.arange(sub_shape[d], dtype=np.float64) * sub_steps[d] for d in range(3)]
    hi_1d = [sub_origin[d] + (np.arange(sub_shape[d], dtype=np.float64) + 1.0) * sub_steps[d] for d in range(3)]
    sub_ext = np.zeros(sub_shape, dtype=bool)
    tol_lo = [1e-9 * max(abs(global_origin[d]), 1.0) for d in range(3)]
    tol_hi = [1e-9 * max(abs(global_upper[d]), 1.0) for d in range(3)]
    on_lo = [abs(sub_origin[d] - global_origin[d]) <= tol_lo[d] for d in range(3)]
    on_hi = [abs(sub_upper[d] - global_upper[d]) <= tol_hi[d] for d in range(3)]
    if on_lo[0]:
        sub_ext[0, :, :] = True
    if on_hi[0]:
        sub_ext[-1, :, :] = True
    if on_lo[1]:
        sub_ext[:, 0, :] = True
    if on_hi[1]:
        sub_ext[:, -1, :] = True
    if on_lo[2]:
        sub_ext[:, :, 0] = True
    if on_hi[2]:
        sub_ext[:, :, -1] = True

    face_a = np.zeros(sub_shape, dtype=bool)
    face_b = np.zeros(sub_shape, dtype=bool)
    allowed = np.zeros(sub_shape, dtype=bool)
    for port in ordered_ports:
        face = port['face']
        axis = _AXIS_INDEX[face[0]]
        is_max = face.endswith('_max')
        if is_max and not on_hi[axis]:
            continue
        if (not is_max) and not on_lo[axis]:
            continue
        m_1d = []
        for d in range(3):
            if d == axis:
                m_1d.append(np.ones(sub_shape[d], dtype=bool))
            else:
                lo_d, hi_d = port['ranges_mm'][d]
                if mode == 'strict':
                    m_1d.append((lo_1d[d] >= lo_d - 1e-9) & (hi_1d[d] <= hi_d + 1e-9))
                else:
                    m_1d.append((hi_1d[d] > lo_d + 1e-12) & (lo_1d[d] < hi_d - 1e-12))
        fm = np.zeros(sub_shape, dtype=bool)
        idx_face = -1 if is_max else 0
        if axis == 0:
            fm[idx_face, :, :] = m_1d[1][:, None] & m_1d[2][None, :]
        elif axis == 1:
            fm[:, idx_face, :] = m_1d[0][:, None] & m_1d[2][None, :]
        else:
            fm[:, :, idx_face] = m_1d[0][:, None] & m_1d[1][None, :]
        allowed |= fm
        if port['side'] == 'A':
            face_a |= fm
        else:
            face_b |= fm
    return face_a, face_b, sub_ext & (~allowed)


def _refine_bridge_clusters(
    verts: np.ndarray,
    non_skin_verts: np.ndarray,
    tmin: np.ndarray,
    tmax: np.ndarray,
    ns_tmin: np.ndarray,
    ns_tmax: np.ndarray,
    bridge: np.ndarray,
    *,
    mode: str,
    d_a: np.ndarray,
    d_b: np.ndarray,
    ordered_ports: list[dict[str, Any]],
    origin: list[float],
    upper: list[float],
    steps: list[float],
    shape: tuple[int, int, int],
    budget_state: dict[str, int],
    max_refine_voxels: int = 4_000_000,
    total_budget_voxels: int = 8_000_000,
) -> dict[str, Any]:
    """Locally refine each bridging cluster (2x then 4x) to prove separation or confirm/flag a leak."""
    struct6 = ndi.generate_binary_structure(3, 1)
    c_lbl, c_cnt = ndi.label(bridge, struct6)
    slices = ndi.find_objects(c_lbl)
    cluster_count = 0
    refinement_passes = 0
    for cid in range(1, c_cnt + 1):
        sl = slices[cid - 1]
        if sl is None:
            continue
        cluster_count += 1
        pad_cells = 2
        i0 = max(0, sl[0].start - pad_cells)
        i1 = min(shape[0], sl[0].stop + pad_cells)
        j0 = max(0, sl[1].start - pad_cells)
        j1 = min(shape[1], sl[1].stop + pad_cells)
        k0 = max(0, sl[2].start - pad_cells)
        k1 = min(shape[2], sl[2].stop + pad_cells)
        sub_origin = [origin[0] + i0 * steps[0], origin[1] + j0 * steps[1], origin[2] + k0 * steps[2]]
        sub_upper = [origin[0] + i1 * steps[0], origin[1] + j1 * steps[1], origin[2] + k1 * steps[2]]

        ray_sel = (
            (tmax[:, 0] >= sub_origin[0] - 1e-6)
            & (tmax[:, 1] >= sub_origin[1] - 1e-6) & (tmin[:, 1] <= sub_upper[1] + 1e-6)
            & (tmax[:, 2] >= sub_origin[2] - 1e-6) & (tmin[:, 2] <= sub_upper[2] + 1e-6)
        )
        ns_box_sel = (
            (ns_tmax[:, 0] >= sub_origin[0] - 1e-6) & (ns_tmin[:, 0] <= sub_upper[0] + 1e-6)
            & (ns_tmax[:, 1] >= sub_origin[1] - 1e-6) & (ns_tmin[:, 1] <= sub_upper[1] + 1e-6)
            & (ns_tmax[:, 2] >= sub_origin[2] - 1e-6) & (ns_tmin[:, 2] <= sub_upper[2] + 1e-6)
        )
        ray_verts = verts[ray_sel]
        box_verts = non_skin_verts[ns_box_sel]

        local_da = d_a[i0:i1, j0:j1, k0:k1]
        local_db = d_b[i0:i1, j0:j1, k0:k1]
        cluster_sealed = False

        for sub in (2, 4):
            sub_shape = ((i1 - i0) * sub, (j1 - j0) * sub, (k1 - k0) * sub)
            sub_vox = int(math.prod(sub_shape))
            if sub_vox > max_refine_voxels or budget_state['used'] + sub_vox > total_budget_voxels:
                return {
                    'state': 'unresolved',
                    'cluster_count': cluster_count,
                    'refinement_passes': refinement_passes,
                    'reason': (
                        f'surface-band {mode} bridge requires {sub_vox} sub-voxels at {sub}x refinement '
                        f'(exceeds budget {max_refine_voxels}/{total_budget_voxels}); re-run with smaller step_mm'
                    ),
                }
            refinement_passes += 1
            budget_state['used'] += sub_vox
            sub_metal = _voxelize_verts(ray_verts, sub_origin, sub_upper, sub_shape)
            sub_hit = _mark_stl_surface_voxels(box_verts, sub_origin, sub_upper, sub_shape)
            sub_pv = (~sub_metal) | sub_hit
            face_a, face_b, _ = _subgrid_port_and_ext_masks(
                ordered_ports, sub_origin, sub_upper, sub_shape, origin, upper
            )

            rep_da = np.repeat(np.repeat(np.repeat(local_da, sub, axis=0), sub, axis=1), sub, axis=2)
            rep_db = np.repeat(np.repeat(np.repeat(local_db, sub, axis=0), sub, axis=1), sub, axis=2)
            term1 = (rep_da | face_a) & sub_pv
            term2 = (rep_db | face_b) & sub_pv

            if not np.any(term1) or not np.any(term2):
                return {
                    'state': 'unresolved',
                    'cluster_count': cluster_count,
                    'refinement_passes': refinement_passes,
                    'reason': f'surface-band {mode} cluster {cid} lacks definite anchor on one side at {sub}x',
                }

            pv_lbl, _ = ndi.label(sub_pv, struct6)
            l1 = np.unique(pv_lbl[term1])
            l2 = np.unique(pv_lbl[term2])
            if np.intersect1d(l1[l1 > 0], l2[l2 > 0]).size == 0:
                cluster_sealed = True
                break

            sub_void = ~sub_metal
            t1_void = term1 & sub_void
            t2_void = term2 & sub_void
            if np.any(t1_void) and np.any(t2_void):
                cv_lbl, _ = ndi.label(sub_void, struct6)
                c1 = np.unique(cv_lbl[t1_void])
                c2 = np.unique(cv_lbl[t2_void])
                if np.intersect1d(c1[c1 > 0], c2[c2 > 0]).size > 0:
                    return {
                        'state': 'fail',
                        'cluster_count': cluster_count,
                        'refinement_passes': refinement_passes,
                        'reason': (
                            f'confirmed {mode} leak at {sub}x local refinement '
                            f'(step ~{max(steps) / sub:.4g} mm) inside cluster {cid} '
                            f'bbox [{sub_origin}, {sub_upper}]'
                        ),
                    }

        if not cluster_sealed:
            return {
                'state': 'unresolved',
                'cluster_count': cluster_count,
                'refinement_passes': refinement_passes,
                'reason': (
                    f'unresolved {mode} surface-band bridge in cluster {cid} '
                    f'bbox [{sub_origin}, {sub_upper}] remained open through 4x local refinement '
                    f'(step ~{max(steps) / 4.0:.4g} mm)'
                ),
            }

    return {
        'state': 'pass',
        'cluster_count': cluster_count,
        'refinement_passes': refinement_passes,
        'reason': None,
    }


def _audit_side_definite_connectivity(
    side_name: str,
    in_idx: int,
    out_idx: int,
    seed_mask: np.ndarray,
    seed_coords_mm: np.ndarray,
    center_side: np.ndarray,
    dv_lbl: np.ndarray,
    definite_void: np.ndarray,
    surface_hit: np.ndarray,
    metal: np.ndarray,
    strict_face_masks: list[np.ndarray],
    overlap_face_masks: list[np.ndarray],
    ordered_ports: list[dict[str, Any]],
    port_openings: list[dict[str, Any]],
    verts: np.ndarray,
    non_skin_verts: np.ndarray,
    tmin: np.ndarray,
    tmax: np.ndarray,
    ns_tmin: np.ndarray,
    ns_tmax: np.ndarray,
    origin: list[float],
    upper: list[float],
    steps: list[float],
    shape: tuple[int, int, int],
    budget_state: dict[str, int],
    max_refine_voxels: int = 4_000_000,
    total_budget_voxels: int = 8_000_000,
) -> dict[str, Any]:
    """Prove every definite_void branch AND every exact 2D port opening merges into ONE interior component.

    Distinct definite_void components sharing a port window are NEVER pre-merged: each must prove
    a continuous interior definite_void path to the main through-branch inside the metal box.
    Likewise, every 2D opening region recovered on the exterior port faces must prove a continuous
    definite_void path into the main through-branch even if narrow enough to lack coarse definite_void.
    """
    struct6 = ndi.generate_binary_structure(3, 1)
    port_dv_in = strict_face_masks[in_idx] & definite_void
    port_dv_out = strict_face_masks[out_idx] & definite_void
    ids_in = set(int(v) for v in np.unique(dv_lbl[port_dv_in]) if v > 0)
    ids_out = set(int(v) for v in np.unique(dv_lbl[port_dv_out]) if v > 0)
    center_dv_ids = set(int(v) for v in np.unique(dv_lbl[center_side]) if v > 0)
    seed_vals = dv_lbl[seed_mask]
    seed_ids = set(int(v) for v in np.unique(seed_vals) if v > 0)
    missing_seeds = seed_mask & (~definite_void)
    side_openings = [op for op in port_openings if op['port_idx'] in (in_idx, out_idx)]

    clusters_used = 0
    passes_used = 0

    def _opening_has_coarse_dv(op: dict[str, Any], s1_mask: np.ndarray) -> bool:
        p_idx = int(op['port_idx'])
        cand = strict_face_masks[p_idx] & definite_void & s1_mask
        if not np.any(cand):
            return False
        ii, jj, kk = np.nonzero(cand)
        coords_3 = (
            origin[0] + (ii + 0.5) * steps[0],
            origin[1] + (jj + 0.5) * steps[1],
            origin[2] + (kk + 0.5) * steps[2],
        )
        u_arr = coords_3[op['ua']]
        v_arr = coords_3[op['va']]
        in_bb = (
            (u_arr >= op['u_min'] - 1e-9) & (u_arr <= op['u_max'] + 1e-9)
            & (v_arr >= op['v_min'] - 1e-9) & (v_arr <= op['v_max'] + 1e-9)
        )
        if not np.any(in_bb):
            return False
        return bool(np.any(_points_in_opening_2d(u_arr[in_bb], v_arr[in_bb], op['outer_poly'], op['hole_polys'])))

    def _audit_narrow_openings(s1_mask: np.ndarray) -> dict[str, Any]:
        nonlocal clusters_used, passes_used
        missing_ops = [op for op in side_openings if not _opening_has_coarse_dv(op, s1_mask)]
        if not missing_ops:
            return {'state': 'pass', 'clusters': clusters_used, 'passes': passes_used, 'reason': None}

        s1_halo6 = ndi.binary_dilation(s1_mask, structure=struct6)
        struct26 = ndi.generate_binary_structure(3, 3)
        s1_halo26 = ndi.binary_dilation(s1_mask, structure=struct26)
        narrow_void = (~metal) & (~s1_mask) & (~s1_halo6)
        possible_side_away = ((~metal) | surface_hit) & (~s1_mask) & (~s1_halo26)
        lo_1d = [origin[d] + np.arange(shape[d], dtype=np.float64) * steps[d] for d in range(3)]
        hi_1d = [origin[d] + (np.arange(shape[d], dtype=np.float64) + 1.0) * steps[d] for d in range(3)]

        worst_op_state = 'pass'
        worst_op_reason: str | None = None

        for op_i, op in enumerate(missing_ops):
            p_idx = int(op['port_idx'])
            ax = int(op['axis'])
            ua, va = int(op['ua']), int(op['va'])
            is_max = str(op['face']).endswith('_max')
            f_slice = -1 if is_max else 0

            u_ov = (hi_1d[ua] > op['u_min'] - 1e-9) & (lo_1d[ua] < op['u_max'] + 1e-9)
            v_ov = (hi_1d[va] > op['v_min'] - 1e-9) & (lo_1d[va] < op['v_max'] + 1e-9)
            open_patch = np.zeros(shape, dtype=bool)
            if ax == 0:
                open_patch[f_slice, :, :] = u_ov[:, None] & v_ov[None, :]
            elif ax == 1:
                open_patch[:, f_slice, :] = u_ov[:, None] & v_ov[None, :]
            else:
                open_patch[:, :, f_slice] = u_ov[:, None] & v_ov[None, :]
            open_patch &= overlap_face_masks[p_idx]
            if not np.any(open_patch):
                return {
                    'state': 'fail',
                    'clusters': clusters_used,
                    'passes': passes_used,
                    'reason': f'{side_name} port_{p_idx} opening_{op_i} maps to empty coarse face patch',
                }

            # Grow ONLY along narrow void strictly away from s1's skin halo so bbox stays compact on large HXs.
            nv_lbl, _ = ndi.label(narrow_void | open_patch, struct6)
            p_ids = np.unique(nv_lbl[open_patch])
            p_ids = p_ids[p_ids > 0]
            comp_mask = np.isin(nv_lbl, p_ids)
            ii, jj, kk = np.nonzero(comp_mask)
            pad = 2
            i0, i1 = max(0, int(ii.min()) - pad), min(shape[0], int(ii.max()) + 1 + pad)
            j0, j1 = max(0, int(jj.min()) - pad), min(shape[1], int(jj.max()) + 1 + pad)
            k0, k1 = max(0, int(kk.min()) - pad), min(shape[2], int(kk.max()) + 1 + pad)

            # Fallback for sub-voxel-wide mouths missed by center sampling: trace surface_hit strictly away from s1_halo26.
            if not np.any(s1_mask[i0:i1, j0:j1, k0:k1]):
                pv_lbl2, _ = ndi.label(possible_side_away | open_patch, struct6)
                p_ids2 = np.unique(pv_lbl2[open_patch])
                p_ids2 = p_ids2[p_ids2 > 0]
                comp2 = np.isin(pv_lbl2, p_ids2)
                ii2, jj2, kk2 = np.nonzero(comp2)
                ti0, ti1 = max(0, int(ii2.min()) - pad), min(shape[0], int(ii2.max()) + 1 + pad)
                tj0, tj1 = max(0, int(jj2.min()) - pad), min(shape[1], int(jj2.max()) + 1 + pad)
                tk0, tk1 = max(0, int(kk2.min()) - pad), min(shape[2], int(kk2.max()) + 1 + pad)
                if (ti1 - ti0) * (tj1 - tj0) * (tk1 - tk0) * 8 <= max_refine_voxels:
                    i0, i1, j0, j1, k0, k1 = ti0, ti1, tj0, tj1, tk0, tk1

            sub_origin = [origin[0] + i0 * steps[0], origin[1] + j0 * steps[1], origin[2] + k0 * steps[2]]
            sub_upper = [origin[0] + i1 * steps[0], origin[1] + j1 * steps[1], origin[2] + k1 * steps[2]]
            ray_sel = (
                (tmax[:, 0] >= sub_origin[0] - 1e-6)
                & (tmax[:, 1] >= sub_origin[1] - 1e-6) & (tmin[:, 1] <= sub_upper[1] + 1e-6)
                & (tmax[:, 2] >= sub_origin[2] - 1e-6) & (tmin[:, 2] <= sub_upper[2] + 1e-6)
            )
            ns_box_sel = (
                (ns_tmax[:, 0] >= sub_origin[0] - 1e-6) & (ns_tmin[:, 0] <= sub_upper[0] + 1e-6)
                & (ns_tmax[:, 1] >= sub_origin[1] - 1e-6) & (ns_tmin[:, 1] <= sub_upper[1] + 1e-6)
                & (ns_tmax[:, 2] >= sub_origin[2] - 1e-6) & (ns_tmin[:, 2] <= sub_upper[2] + 1e-6)
            )
            ray_verts = verts[ray_sel]
            box_verts = non_skin_verts[ns_box_sel]
            local_s1 = s1_mask[i0:i1, j0:j1, k0:k1]

            clusters_used += 1
            op_connected = False
            op_confirmed_blocked = False
            op_unres_reason: str | None = None

            for sub in (2, 4):
                sub_shape = ((i1 - i0) * sub, (j1 - j0) * sub, (k1 - k0) * sub)
                sub_vox = int(math.prod(sub_shape))
                if sub_vox > max_refine_voxels or budget_state['used'] + sub_vox > total_budget_voxels:
                    op_unres_reason = f'{side_name} port_{p_idx} opening_{op_i} refinement exceeds budget ({sub_vox})'
                    break
                passes_used += 1
                budget_state['used'] += sub_vox
                sub_metal = _voxelize_verts(ray_verts, sub_origin, sub_upper, sub_shape)
                sub_hit = _mark_stl_surface_voxels(box_verts, sub_origin, sub_upper, sub_shape)
                sub_dv = (~sub_metal) & (~sub_hit)
                sub_pv = (~sub_metal) | sub_hit
                rep_s1 = np.repeat(np.repeat(np.repeat(local_s1, sub, axis=0), sub, axis=1), sub, axis=2)

                sub_steps = [(sub_upper[d] - sub_origin[d]) / sub_shape[d] for d in range(3)]
                sub_lo = [sub_origin[d] + np.arange(sub_shape[d], dtype=np.float64) * sub_steps[d] for d in range(3)]
                sub_hi = [sub_origin[d] + (np.arange(sub_shape[d], dtype=np.float64) + 1.0) * sub_steps[d] for d in range(3)]
                sub_mid = [sub_origin[d] + (np.arange(sub_shape[d], dtype=np.float64) + 0.5) * sub_steps[d] for d in range(3)]

                # Exact 2D opening polygon mask on the sub-grid exterior port face.
                uu, vv = np.meshgrid(sub_mid[ua], sub_mid[va], indexing='ij')
                in_op_2d = _points_in_opening_2d(uu, vv, op['outer_poly'], op['hole_polys'])
                ov_u = (sub_hi[ua] > op['u_min'] - 1e-9) & (sub_lo[ua] < op['u_max'] + 1e-9)
                ov_v = (sub_hi[va] > op['v_min'] - 1e-9) & (sub_lo[va] < op['v_max'] + 1e-9)
                ov_op_2d = ov_u[:, None] & ov_v[None, :]

                sub_face_strict_op = np.zeros(sub_shape, dtype=bool)
                sub_face_ov_op = np.zeros(sub_shape, dtype=bool)
                if ax == 0:
                    if (is_max and i1 == shape[0]) or ((not is_max) and i0 == 0):
                        sub_face_strict_op[f_slice, :, :] = in_op_2d
                        sub_face_ov_op[f_slice, :, :] = ov_op_2d
                elif ax == 1:
                    if (is_max and j1 == shape[1]) or ((not is_max) and j0 == 0):
                        sub_face_strict_op[:, f_slice, :] = in_op_2d
                        sub_face_ov_op[:, f_slice, :] = ov_op_2d
                else:
                    if (is_max and k1 == shape[2]) or ((not is_max) and k0 == 0):
                        sub_face_strict_op[:, :, f_slice] = in_op_2d
                        sub_face_ov_op[:, :, f_slice] = ov_op_2d

                open_dv = sub_face_strict_op & sub_dv
                targ_dv = rep_s1 & sub_dv
                if np.any(open_dv) and np.any(targ_dv):
                    slbl, _ = ndi.label(sub_dv, struct6)
                    c_open = np.unique(slbl[open_dv])
                    c_targ = np.unique(slbl[targ_dv])
                    if np.intersect1d(c_open[c_open > 0], c_targ[c_targ > 0]).size > 0:
                        op_connected = True
                        break

                # Track interior cut faces of local box; only prove blocked if possible_void cannot reach rep_s1 OR cut faces.
                cut_bnd = np.zeros(sub_shape, dtype=bool)
                if i0 > 0:
                    cut_bnd[0, :, :] = True
                if i1 < shape[0]:
                    cut_bnd[-1, :, :] = True
                if j0 > 0:
                    cut_bnd[:, 0, :] = True
                if j1 < shape[1]:
                    cut_bnd[:, -1, :] = True
                if k0 > 0:
                    cut_bnd[:, :, 0] = True
                if k1 < shape[2]:
                    cut_bnd[:, :, -1] = True

                open_pv = sub_face_ov_op & sub_pv
                if np.any(open_pv):
                    pvlbl, _ = ndi.label(sub_pv, struct6)
                    k_open = np.unique(pvlbl[open_pv])
                    k_open = k_open[k_open > 0]
                    k_reach = np.unique(pvlbl[(rep_s1 | cut_bnd) & sub_pv])
                    k_reach = k_reach[k_reach > 0]
                    if np.intersect1d(k_open, k_reach).size == 0:
                        op_confirmed_blocked = True
                        break

            if not op_connected:
                if op_confirmed_blocked:
                    worst_op_state = 'fail'
                    worst_op_reason = (
                        f'confirmed {side_name} port_{p_idx} narrow opening_{op_i} '
                        f'(area={op["area_mm2"]:.4g} mm2) is a disconnected blind branch'
                    )
                    break
                if worst_op_state != 'fail':
                    worst_op_state = 'unresolved'
                    worst_op_reason = op_unres_reason or (
                        f'unresolved {side_name} port_{p_idx} narrow opening_{op_i} '
                        f'(area={op["area_mm2"]:.4g} mm2) could not prove definite_void connection to main channel'
                    )

        return {'state': worst_op_state, 'clusters': clusters_used, 'passes': passes_used, 'reason': worst_op_reason}

    # Fast path: ONE single coarse definite_void component owns ALL inlet openings, ALL outlet openings,
    # ALL seeds, AND every definite_void sub-region inside center_side, AND every individual 2D port opening!
    all_req = ids_in | ids_out | seed_ids | center_dv_ids
    if ids_in and ids_out and seed_ids and not np.any(missing_seeds) and len(all_req) == 1:
        s1_fast = dv_lbl == next(iter(all_req))
        return _audit_narrow_openings(s1_fast)

    def _refine_port_anchor(p_idx: int) -> tuple[str, set[int], str | None]:
        nonlocal clusters_used, passes_used
        port_cells = overlap_face_masks[p_idx] & ((~metal) | surface_hit)
        if not np.any(port_cells):
            port_cells = overlap_face_masks[p_idx]
        if not np.any(port_cells):
            return 'fail', set(), f'{side_name} port_{p_idx} has empty face mask'
        ii, jj, kk = np.nonzero(port_cells)
        pad = 2
        i0, i1 = max(0, int(ii.min()) - pad), min(shape[0], int(ii.max()) + 1 + pad)
        j0, j1 = max(0, int(jj.min()) - pad), min(shape[1], int(jj.max()) + 1 + pad)
        k0, k1 = max(0, int(kk.min()) - pad), min(shape[2], int(kk.max()) + 1 + pad)
        sub_origin = [origin[0] + i0 * steps[0], origin[1] + j0 * steps[1], origin[2] + k0 * steps[2]]
        sub_upper = [origin[0] + i1 * steps[0], origin[1] + j1 * steps[1], origin[2] + k1 * steps[2]]

        ray_sel = (
            (tmax[:, 0] >= sub_origin[0] - 1e-6)
            & (tmax[:, 1] >= sub_origin[1] - 1e-6) & (tmin[:, 1] <= sub_upper[1] + 1e-6)
            & (tmax[:, 2] >= sub_origin[2] - 1e-6) & (tmin[:, 2] <= sub_upper[2] + 1e-6)
        )
        ns_box_sel = (
            (ns_tmax[:, 0] >= sub_origin[0] - 1e-6) & (ns_tmin[:, 0] <= sub_upper[0] + 1e-6)
            & (ns_tmax[:, 1] >= sub_origin[1] - 1e-6) & (ns_tmin[:, 1] <= sub_upper[1] + 1e-6)
            & (ns_tmax[:, 2] >= sub_origin[2] - 1e-6) & (ns_tmin[:, 2] <= sub_upper[2] + 1e-6)
        )
        ray_verts = verts[ray_sel]
        box_verts = non_skin_verts[ns_box_sel]
        local_dv = np.where(center_side[i0:i1, j0:j1, k0:k1], dv_lbl[i0:i1, j0:j1, k0:k1], 0)
        if not np.any(local_dv > 0):
            return 'unresolved', set(), f'{side_name} port_{p_idx} lacks adjacent coarse definite_void'

        clusters_used += 1
        for sub in (2, 4):
            sub_shape = ((i1 - i0) * sub, (j1 - j0) * sub, (k1 - k0) * sub)
            sub_vox = int(math.prod(sub_shape))
            if sub_vox > max_refine_voxels or budget_state['used'] + sub_vox > total_budget_voxels:
                return 'unresolved', set(), f'{side_name} port_{p_idx} refinement exceeds voxel budget ({sub_vox})'
            passes_used += 1
            budget_state['used'] += sub_vox
            sub_metal = _voxelize_verts(ray_verts, sub_origin, sub_upper, sub_shape)
            sub_hit = _mark_stl_surface_voxels(box_verts, sub_origin, sub_upper, sub_shape)
            sub_dv = (~sub_metal) & (~sub_hit)
            sub_pv = (~sub_metal) | sub_hit
            fa_s, fb_s, _ = _subgrid_port_and_ext_masks(
                [ordered_ports[p_idx]], sub_origin, sub_upper, sub_shape, origin, upper, mode='strict'
            )
            fa_o, fb_o, _ = _subgrid_port_and_ext_masks(
                [ordered_ports[p_idx]], sub_origin, sub_upper, sub_shape, origin, upper, mode='overlap'
            )
            sub_face_strict = fa_s if side_name == 'A' else fb_s
            sub_face_overlap = fa_o if side_name == 'A' else fb_o
            rep_dv_ids = np.repeat(np.repeat(np.repeat(local_dv, sub, axis=0), sub, axis=1), sub, axis=2)

            p_open_dv = sub_face_strict & sub_dv
            int_dv = (rep_dv_ids > 0) & sub_dv
            if np.any(p_open_dv) and np.any(int_dv):
                s_lbl, _ = ndi.label(sub_dv, struct6)
                p_comps = np.unique(s_lbl[p_open_dv])
                p_comps = p_comps[p_comps > 0]
                reached_mask = np.isin(s_lbl, p_comps) & (rep_dv_ids > 0)
                reached_ids = set(int(v) for v in np.unique(rep_dv_ids[reached_mask]) if v > 0)
                if reached_ids:
                    return 'pass', reached_ids, None

            # Confirm solid blockage ONLY when possible_void itself disconnects (avoids false fail on micro-openings).
            p_open_pv = sub_face_overlap & sub_pv
            int_pv = (rep_dv_ids > 0) & sub_pv
            if not np.any(p_open_pv):
                return 'fail', set(), f'confirmed {side_name} port_{p_idx} sealed by metal cap at {sub}x refinement'
            pv_lbl, _ = ndi.label(sub_pv, struct6)
            p1 = np.unique(pv_lbl[p_open_pv])
            p2 = np.unique(pv_lbl[int_pv])
            if np.intersect1d(p1[p1 > 0], p2[p2 > 0]).size == 0:
                return 'fail', set(), f'confirmed {side_name} port_{p_idx} disconnected from channel at {sub}x refinement'
        return 'unresolved', set(), f'unresolved {side_name} port_{p_idx} definite_void opening through 4x refinement'

    if not ids_in:
        st, ids_in, rsn = _refine_port_anchor(in_idx)
        if st != 'pass':
            return {'state': st, 'clusters': clusters_used, 'passes': passes_used, 'reason': rsn}
    if not ids_out:
        st, ids_out, rsn = _refine_port_anchor(out_idx)
        if st != 'pass':
            return {'state': st, 'clusters': clusters_used, 'passes': passes_used, 'reason': rsn}

    # Anchor from a SINGLE root component; every definite_void component in center_side must prove interior connectivity!
    required_ids = set(ids_in) | set(ids_out) | set(seed_ids) | center_dv_ids
    shared_io = ids_in & ids_out
    root_id = min(shared_io) if shared_io else min(ids_in)
    connected_ids = {root_id}
    possible_side = center_side | (surface_hit & ndi.binary_dilation(center_side, structure=struct6))

    # Track individual exact physical seed coordinates whose coarse cell is not yet in definite_void.
    pending_seed_pts = np.empty((0, 3), dtype=np.float64)
    if np.any(missing_seeds) and len(seed_coords_mm):
        s_ix = np.clip(np.floor((seed_coords_mm[:, 0] - origin[0]) / steps[0]).astype(np.intp), 0, shape[0] - 1)
        s_iy = np.clip(np.floor((seed_coords_mm[:, 1] - origin[1]) / steps[1]).astype(np.intp), 0, shape[1] - 1)
        s_iz = np.clip(np.floor((seed_coords_mm[:, 2] - origin[2]) / steps[2]).astype(np.intp), 0, shape[2] - 1)
        is_miss = missing_seeds[s_ix, s_iy, s_iz]
        pending_seed_pts = seed_coords_mm[is_miss].copy()

    for _ in range(8):
        rem_ids = required_ids - connected_ids
        if not rem_ids and len(pending_seed_pts) == 0:
            return _audit_narrow_openings(np.isin(dv_lbl, list(connected_ids)))

        s1 = np.isin(dv_lbl, list(connected_ids))
        miss_mask = np.zeros(shape, dtype=bool)
        if len(pending_seed_pts):
            m_ix = np.clip(np.floor((pending_seed_pts[:, 0] - origin[0]) / steps[0]).astype(np.intp), 0, shape[0] - 1)
            m_iy = np.clip(np.floor((pending_seed_pts[:, 1] - origin[1]) / steps[1]).astype(np.intp), 0, shape[1] - 1)
            m_iz = np.clip(np.floor((pending_seed_pts[:, 2] - origin[2]) / steps[2]).astype(np.intp), 0, shape[2] - 1)
            miss_mask[m_ix, m_iy, m_iz] = True
        s2 = np.isin(dv_lbl, list(rem_ids)) | miss_mask
        gap = _extract_bridge_voxels(possible_side, surface_hit, s1, s2, struct6)
        if not np.any(gap):
            return {
                'state': 'fail',
                'clusters': clusters_used,
                'passes': passes_used,
                'reason': (
                    f'{side_name} has disconnected definite_void branch/blind leg '
                    f'(root={sorted(connected_ids)}, disconnected={sorted(rem_ids)})'
                ),
            }

        g_lbl, g_cnt = ndi.label(gap, struct6)
        g_slices = ndi.find_objects(g_lbl)
        progressed = False
        saw_unresolved_reason: str | None = None
        all_clusters_confirmed_blocked = True

        for cid in range(1, g_cnt + 1):
            sl = g_slices[cid - 1]
            if sl is None:
                continue
            clusters_used += 1
            pad = 2
            i0 = max(0, sl[0].start - pad)
            i1 = min(shape[0], sl[0].stop + pad)
            j0 = max(0, sl[1].start - pad)
            j1 = min(shape[1], sl[1].stop + pad)
            k0 = max(0, sl[2].start - pad)
            k1 = min(shape[2], sl[2].stop + pad)
            sub_origin = [origin[0] + i0 * steps[0], origin[1] + j0 * steps[1], origin[2] + k0 * steps[2]]
            sub_upper = [origin[0] + i1 * steps[0], origin[1] + j1 * steps[1], origin[2] + k1 * steps[2]]

            ray_sel = (
                (tmax[:, 0] >= sub_origin[0] - 1e-6)
                & (tmax[:, 1] >= sub_origin[1] - 1e-6) & (tmin[:, 1] <= sub_upper[1] + 1e-6)
                & (tmax[:, 2] >= sub_origin[2] - 1e-6) & (tmin[:, 2] <= sub_upper[2] + 1e-6)
            )
            ns_box_sel = (
                (ns_tmax[:, 0] >= sub_origin[0] - 1e-6) & (ns_tmin[:, 0] <= sub_upper[0] + 1e-6)
                & (ns_tmax[:, 1] >= sub_origin[1] - 1e-6) & (ns_tmin[:, 1] <= sub_upper[1] + 1e-6)
                & (ns_tmax[:, 2] >= sub_origin[2] - 1e-6) & (ns_tmin[:, 2] <= sub_upper[2] + 1e-6)
            )
            ray_verts = verts[ray_sel]
            box_verts = non_skin_verts[ns_box_sel]

            local_s1 = s1[i0:i1, j0:j1, k0:k1]
            local_dv_rem = np.where(np.isin(dv_lbl[i0:i1, j0:j1, k0:k1], list(rem_ids)), dv_lbl[i0:i1, j0:j1, k0:k1], 0)
            in_box_seed = (
                (pending_seed_pts[:, 0] >= sub_origin[0]) & (pending_seed_pts[:, 0] <= sub_upper[0])
                & (pending_seed_pts[:, 1] >= sub_origin[1]) & (pending_seed_pts[:, 1] <= sub_upper[1])
                & (pending_seed_pts[:, 2] >= sub_origin[2]) & (pending_seed_pts[:, 2] <= sub_upper[2])
            ) if len(pending_seed_pts) else np.zeros(0, dtype=bool)
            if not np.any(local_s1) or (not np.any(local_dv_rem > 0) and not np.any(in_box_seed)):
                continue

            cluster_connected = False
            cluster_confirmed_blocked = False
            for sub in (2, 4):
                sub_shape = ((i1 - i0) * sub, (j1 - j0) * sub, (k1 - k0) * sub)
                sub_vox = int(math.prod(sub_shape))
                if sub_vox > max_refine_voxels or budget_state['used'] + sub_vox > total_budget_voxels:
                    return {
                        'state': 'unresolved',
                        'clusters': clusters_used,
                        'passes': passes_used,
                        'reason': f'{side_name} through-connectivity refinement exceeds budget ({sub_vox})',
                    }
                passes_used += 1
                budget_state['used'] += sub_vox
                sub_metal = _voxelize_verts(ray_verts, sub_origin, sub_upper, sub_shape)
                sub_hit = _mark_stl_surface_voxels(box_verts, sub_origin, sub_upper, sub_shape)
                sub_dv = (~sub_metal) & (~sub_hit)
                sub_pv = (~sub_metal) | sub_hit

                rep_s1 = np.repeat(np.repeat(np.repeat(local_s1, sub, axis=0), sub, axis=1), sub, axis=2)
                rep_rem = np.repeat(np.repeat(np.repeat(local_dv_rem, sub, axis=0), sub, axis=1), sub, axis=2)
                sub_steps = [(sub_upper[d] - sub_origin[d]) / sub_shape[d] for d in range(3)]
                seed_sub_mask = np.zeros(sub_shape, dtype=bool)
                box_seed_idx = np.flatnonzero(in_box_seed)
                box_seed_ijk: list[tuple[int, int, int, int]] = []
                for s_global_i in box_seed_idx.tolist():
                    pt = pending_seed_pts[s_global_i]
                    si = int(np.clip(math.floor((pt[0] - sub_origin[0]) / sub_steps[0]), 0, sub_shape[0] - 1))
                    sj = int(np.clip(math.floor((pt[1] - sub_origin[1]) / sub_steps[1]), 0, sub_shape[1] - 1))
                    sk = int(np.clip(math.floor((pt[2] - sub_origin[2]) / sub_steps[2]), 0, sub_shape[2] - 1))
                    seed_sub_mask[si, sj, sk] = True
                    box_seed_ijk.append((s_global_i, si, sj, sk))

                t1_dv = rep_s1 & sub_dv
                t2_dv = ((rep_rem > 0) | seed_sub_mask) & sub_dv
                if np.any(t1_dv) and np.any(t2_dv):
                    slbl, _ = ndi.label(sub_dv, struct6)
                    c1 = np.unique(slbl[t1_dv])
                    c1 = c1[c1 > 0]
                    in_c1 = np.isin(slbl, c1)
                    new_ids = set(int(v) for v in np.unique(rep_rem[in_c1 & (rep_rem > 0)]) if v > 0)
                    if new_ids:
                        connected_ids.update(new_ids)
                        progressed = True
                        cluster_connected = True
                    if box_seed_ijk:
                        keep_mask = np.ones(len(pending_seed_pts), dtype=bool)
                        for s_global_i, si, sj, sk in box_seed_ijk:
                            if in_c1[si, sj, sk]:
                                keep_mask[s_global_i] = False
                                progressed = True
                                cluster_connected = True
                        if not np.all(keep_mask):
                            pending_seed_pts = pending_seed_pts[keep_mask]
                    if cluster_connected:
                        break

                # Prove solid metal blockage ONLY when possible_void itself disconnects (avoids false fail on micro-slits).
                t1_pv = rep_s1 & sub_pv
                t2_pv = ((rep_rem > 0) | seed_sub_mask) & sub_pv
                if not np.any(t1_pv) or not np.any(t2_pv):
                    cluster_confirmed_blocked = True
                    break
                pvlbl, _ = ndi.label(sub_pv, struct6)
                k1_ids = np.unique(pvlbl[t1_pv])
                k2_ids = np.unique(pvlbl[t2_pv])
                if np.intersect1d(k1_ids[k1_ids > 0], k2_ids[k2_ids > 0]).size == 0:
                    cluster_confirmed_blocked = True
                    break

            if not cluster_connected:
                if not cluster_confirmed_blocked:
                    all_clusters_confirmed_blocked = False
                    saw_unresolved_reason = (
                        f'unresolved {side_name} definite_void disconnection in bbox [{sub_origin}, {sub_upper}] '
                        f'remained narrow/unproven through 4x refinement (step ~{max(steps) / 4.0:.4g} mm)'
                    )

        if not progressed:
            if all_clusters_confirmed_blocked:
                return {
                    'state': 'fail',
                    'clusters': clusters_used,
                    'passes': passes_used,
                    'reason': (
                        f'confirmed {side_name} channel blockage or blind branch '
                        f'(root={sorted(connected_ids)}, disconnected={sorted(rem_ids)})'
                    ),
                }
            return {
                'state': 'unresolved',
                'clusters': clusters_used,
                'passes': passes_used,
                'reason': saw_unresolved_reason or f'unresolved {side_name} definite_void disconnection',
            }

    return {
        'state': 'unresolved',
        'clusters': clusters_used,
        'passes': passes_used,
        'reason': f'{side_name} definite_void connectivity exceeded maximum iteration count',
    }


def _audit_surface_band_isolation(
    verts: np.ndarray,
    non_skin_verts: np.ndarray,
    metal: np.ndarray,
    surface_hit: np.ndarray,
    center_passed: bool,
    ordered_ports: list[dict[str, Any]],
    port_openings: list[dict[str, Any]],
    strict_face_masks: list[np.ndarray],
    overlap_face_masks: list[np.ndarray],
    seed_a: np.ndarray,
    seed_b: np.ndarray,
    seed_a_raw: np.ndarray,
    seed_b_raw: np.ndarray,
    seed_a_coords_mm: np.ndarray,
    seed_b_coords_mm: np.ndarray,
    origin: list[float],
    upper: list[float],
    steps: list[float],
    shape: tuple[int, int, int],
    initial_sub_voxels: int = 0,
) -> dict[str, Any]:
    """Conservatively verify BOTH continuous-STL isolation (possible_void) and through-connectivity (definite_void)."""
    definite_metal = metal & (~surface_hit)
    definite_void = (~metal) & (~surface_hit)
    possible_void = ~definite_metal
    struct6 = ndi.generate_binary_structure(3, 1)

    # Isolation upper bound uses positive-area port overlap masks so micro-openings near window edges are never dropped!
    port_pv = [fm & possible_void for fm in overlap_face_masks]
    a_anchors = port_pv[0] | port_pv[1] | seed_a_raw
    b_anchors = port_pv[2] | port_pv[3] | seed_b_raw

    pv_lbl, _ = ndi.label(possible_void, struct6)
    a_ids = np.unique(pv_lbl[a_anchors])
    a_ids = a_ids[a_ids > 0]
    b_ids = np.unique(pv_lbl[b_anchors])
    b_ids = b_ids[b_ids > 0]

    coarse_ab = bool(np.intersect1d(a_ids, b_ids).size > 0)
    info: dict[str, Any] = {
        'state': 'pass',
        'surface_hit_voxels': int(np.count_nonzero(surface_hit)),
        'definite_metal_voxels': int(np.count_nonzero(definite_metal)),
        'definite_void_voxels': int(np.count_nonzero(definite_void)),
        'coarse_ab_bridge': coarse_ab,
        'cluster_count': 0,
        'refinement_passes': 0,
        'total_sub_voxels': int(initial_sub_voxels),
        'through_connectivity': {'A': 'not_checked', 'B': 'not_checked'},
        'reasons': [],
    }

    if not center_passed:
        info['state'] = 'fail'
        if coarse_ab:
            info['reasons'].append('surface-band confirms coarse A-B bridge')
        return info

    cv_lbl, _ = ndi.label(~metal, struct6)
    ca_ids = np.unique(cv_lbl[seed_a & (~metal)])
    ca_ids = ca_ids[ca_ids > 0]
    cb_ids = np.unique(cv_lbl[seed_b & (~metal)])
    cb_ids = cb_ids[cb_ids > 0]
    center_a = np.isin(cv_lbl, ca_ids)
    center_b = np.isin(cv_lbl, cb_ids)
    d_a = center_a & (~surface_hit)
    d_b = center_b & (~surface_hit)

    tmin = verts.min(axis=1)
    tmax = verts.max(axis=1)
    ns_tmin = non_skin_verts.min(axis=1) if len(non_skin_verts) else np.empty((0, 3))
    ns_tmax = non_skin_verts.max(axis=1) if len(non_skin_verts) else np.empty((0, 3))
    budget_state = {'used': int(initial_sub_voxels)}
    worst_state = 'pass'

    # Direction 1 (Upper bound / Isolation): rule out any continuous A <-> B cross-flow bridge.
    if coarse_ab:
        if not np.any(d_a) or not np.any(d_b):
            worst_state = 'unresolved'
            info['reasons'].append(
                'surface-band A-B bridge present and channel lacks definite_void core at coarse step_mm; re-run finer'
            )
        else:
            s1_mark = d_a | a_anchors
            s2_mark = d_b | b_anchors
            bridge_ab = _extract_bridge_voxels(possible_void, surface_hit, s1_mark, s2_mark, struct6)
            if not np.any(bridge_ab):
                worst_state = 'unresolved'
                info['reasons'].append('coarse A-B surface-band bridge could not be localized into a cut-set')
            else:
                ref_ab = _refine_bridge_clusters(
                    verts, non_skin_verts, tmin, tmax, ns_tmin, ns_tmax, bridge_ab,
                    mode='ab_crossflow', d_a=d_a, d_b=d_b,
                    ordered_ports=ordered_ports, origin=origin, upper=upper, steps=steps, shape=shape,
                    budget_state=budget_state,
                )
                info['cluster_count'] += ref_ab['cluster_count']
                info['refinement_passes'] += ref_ab['refinement_passes']
                if ref_ab['state'] != 'pass':
                    worst_state = 'fail' if ref_ab['state'] == 'fail' else ('fail' if worst_state == 'fail' else 'unresolved')
                    if ref_ab['reason']:
                        info['reasons'].append(ref_ab['reason'])

    # Direction 2 (Lower bound / Through-Connectivity): prove open definite_void paths without pre-merging port branches.
    dv_lbl, _ = ndi.label(definite_void, struct6)
    for side_name, in_idx, out_idx, s_mask, s_coords, c_side in (
        ('A', 0, 1, seed_a_raw, seed_a_coords_mm, center_a),
        ('B', 2, 3, seed_b_raw, seed_b_coords_mm, center_b),
    ):
        conn = _audit_side_definite_connectivity(
            side_name, in_idx, out_idx, s_mask, s_coords, c_side, dv_lbl, definite_void, surface_hit, metal,
            strict_face_masks, overlap_face_masks, ordered_ports, port_openings, verts, non_skin_verts,
            tmin, tmax, ns_tmin, ns_tmax, origin, upper, steps, shape, budget_state,
        )
        info['through_connectivity'][side_name] = conn['state']
        info['cluster_count'] += conn['clusters']
        info['refinement_passes'] += conn['passes']
        if conn['state'] != 'pass':
            worst_state = 'fail' if conn['state'] == 'fail' else ('fail' if worst_state == 'fail' else 'unresolved')
            if conn['reason']:
                info['reasons'].append(conn['reason'])

    info['total_sub_voxels'] = budget_state['used']
    info['state'] = worst_state
    return info


def _load_bundle_seeds(
    bundle_dir: Path,
    mapping: dict[str, Any],
    origin_mm: list[float],
    steps_mm: list[float],
    shape: tuple[int, int, int],
    *,
    clearance_mm: float = 0.10,
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Build certified deep A/B channel seed masks using the global Lipschitz envelope Gmax.

    For any phase node p mapped to voxel center c:
        dist(c, {q = 0}) >= |q(p)| / Gmax - ||p - c||_2.
    Requiring dist(c, {q = 0}) > 0.5 * t_max + clearance_mm guarantees that c lies strictly
    on the same side of {q = 0} as p AND strictly in fluid with F(c) > clearance_mm.
    """
    topo = str(mapping['tpms']['topology'])
    if topo not in ('Gyroid', 'Diamond'):
        raise ValueError(f'Unsupported topology for bundle seeds: {topo!r}')
    delta = _finite_float(mapping['tpms']['delta_levelset'], 'tpms.delta_levelset')
    g_max = _finite_float(mapping['wall']['Gmax'], 'wall.Gmax')
    if g_max <= 0.0:
        raise ValueError(f'wall.Gmax must be strictly positive, got {g_max!r}')
    t_max_decl = _finite_float(mapping['fields']['t']['max_mm'], 'fields.t.max_mm')
    t_min_decl = _finite_float(mapping['fields']['t']['min_mm'], 'fields.t.min_mm')
    if t_min_decl <= 0.0 or t_max_decl < t_min_decl:
        raise ValueError(f'Invalid declared wall thickness range [{t_min_decl}, {t_max_decl}]')

    tables: dict[str, np.ndarray] = {}
    for fname in ('phase_x.csv', 'phase_y.csv', 'phase_z.csv', 'tfield.csv', 'Lfield.csv'):
        arr = np.loadtxt(bundle_dir / fname, delimiter=',', ndmin=2)
        if arr.ndim != 2 or arr.shape[1] != 4 or arr.shape[0] == 0:
            raise ValueError(f'{fname}: expected non-empty (N, 4) CSV, got shape {arr.shape}')
        if not np.isfinite(arr).all():
            raise ValueError(f'{fname}: contains non-finite values')
        tables[fname] = arr

    px_data = tables['phase_x.csv']
    py_data = tables['phase_y.csv']
    pz_data = tables['phase_z.csv']
    t_data = tables['tfield.csv']
    l_data = tables['Lfield.csv']
    coords = px_data[:, :3]
    for fname in ('phase_y.csv', 'phase_z.csv', 'tfield.csv', 'Lfield.csv'):
        other = tables[fname]
        if other.shape != px_data.shape or not np.allclose(other[:, :3], coords, rtol=0.0, atol=1e-7):
            raise ValueError(f'{fname}: grid shape or coordinates do not match phase_x.csv')
    if np.any(t_data[:, 3] <= 0.0) or np.any(l_data[:, 3] <= 2.0 * t_data[:, 3]):
        raise ValueError('Bundle violates physical requirement L > 2*t > 0')

    t_max = max(t_max_decl, float(t_data[:, 3].max()))
    sx, cx = np.sin(px_data[:, 3]), np.cos(px_data[:, 3])
    sy, cy = np.sin(py_data[:, 3]), np.cos(py_data[:, 3])
    sz, cz = np.sin(pz_data[:, 3]), np.cos(pz_data[:, 3])
    if topo == 'Gyroid':
        q = sx * cy + sy * cz + sz * cx - delta
    else:
        q = sx * sy * sz + sx * cy * cz + cx * sy * cz + cx * cy * sz - delta

    ix = np.clip(np.floor((coords[:, 0] - origin_mm[0]) / steps_mm[0]).astype(np.intp), 0, shape[0] - 1)
    iy = np.clip(np.floor((coords[:, 1] - origin_mm[1]) / steps_mm[1]).astype(np.intp), 0, shape[1] - 1)
    iz = np.clip(np.floor((coords[:, 2] - origin_mm[2]) / steps_mm[2]).astype(np.intp), 0, shape[2] - 1)
    cx_v = origin_mm[0] + (ix + 0.5) * steps_mm[0]
    cy_v = origin_mm[1] + (iy + 0.5) * steps_mm[1]
    cz_v = origin_mm[2] + (iz + 0.5) * steps_mm[2]
    dist_to_center = np.sqrt((coords[:, 0] - cx_v) ** 2 + (coords[:, 1] - cy_v) ** 2 + (coords[:, 2] - cz_v) ** 2)

    # Certified global lower bound on geometric clearance and truncated F = min(R, |d|) - 0.5*T.
    d_center_lb = np.abs(q) / g_max - dist_to_center
    r_mm_val = mapping['wall'].get('R_mm')
    d_trunc_lb = np.minimum(float(r_mm_val), d_center_lb) if r_mm_val is not None else d_center_lb
    geom_clearance_lb = d_center_lb - 0.5 * t_max
    f_trunc_lb = d_trunc_lb - 0.5 * t_max
    eff_clearance = max(_finite_float(clearance_mm, 'clearance_mm'), 0.2 * t_min_decl)
    deep = geom_clearance_lb > eff_clearance

    dom = [_finite_float(v, f'domain_mm[{d}]') for d, v in enumerate(mapping['domain_mm'])]
    margin = [min(0.5, 0.05 * dom[d]) for d in range(3)]
    inside_core = (
        (coords[:, 0] > margin[0]) & (coords[:, 0] < dom[0] - margin[0])
        & (coords[:, 1] > margin[1]) & (coords[:, 1] < dom[1] - margin[1])
        & (coords[:, 2] > margin[2]) & (coords[:, 2] < dom[2] - margin[2])
        & (cx_v > margin[0]) & (cx_v < dom[0] - margin[0])
        & (cy_v > margin[1]) & (cy_v < dom[1] - margin[1])
        & (cz_v > margin[2]) & (cz_v < dom[2] - margin[2])
    )
    seed_a = np.zeros(shape, dtype=bool)
    seed_b = np.zeros(shape, dtype=bool)
    mask_a = deep & inside_core & (q < 0.0)
    mask_b = deep & inside_core & (q > 0.0)
    if np.any(mask_a):
        seed_a[ix[mask_a], iy[mask_a], iz[mask_a]] = True
    if np.any(mask_b):
        seed_b[ix[mask_b], iy[mask_b], iz[mask_b]] = True

    meta = {
        'A': int(np.count_nonzero(seed_a)),
        'B': int(np.count_nonzero(seed_b)),
        'clearance_mm': eff_clearance,
        'min_geometric_clearance_A_mm': float(geom_clearance_lb[mask_a].min()) if np.any(mask_a) else None,
        'min_geometric_clearance_B_mm': float(geom_clearance_lb[mask_b].min()) if np.any(mask_b) else None,
        'min_certified_F_A_mm': float(f_trunc_lb[mask_a].min()) if np.any(mask_a) else None,
        'min_certified_F_B_mm': float(f_trunc_lb[mask_b].min()) if np.any(mask_b) else None,
    }
    return seed_a, seed_b, meta


def audit_shelled_stl(
    stl_path: Path,
    *,
    domain_mm: list[float],
    ports: list[dict[str, Any]],
    t_shell_mm: float = 1.5,
    step_mm: float = 0.25,
    seed_a_pts_mm: np.ndarray | None = None,
    seed_b_pts_mm: np.ndarray | None = None,
    bundle_dir: Path | None = None,
    mapping: dict[str, Any] | None = None,
    max_self_intersection_tris: int = 200_000,
) -> dict[str, Any]:
    """Audit a workstation binary STL end-to-end: manifoldness, single shell, bbox, 2D exterior faces, 6/26 partition, and two-sided surface-band verification."""
    dom = [_finite_float(v, f'domain_mm[{i}]') for i, v in enumerate(domain_mm)]
    s = _finite_float(t_shell_mm, 't_shell_mm')
    h = _finite_float(step_mm, 'step_mm')
    if h <= 0.0:
        raise ValueError('step_mm must be positive finite')
    compute_port_boxes(ports, dom, t_shell_mm=s, eta_mm=min(0.1, 0.25 * s))
    by_id = {(p['side'], p['role']): p for p in ports}
    ordered_ports = [by_id[k] for k in _CANONICAL_PORTS]

    stl_report = inspect_binary_stl(stl_path, max_self_intersection_tris=max_self_intersection_tris)
    origin = [-s, -s, -s]
    upper = [d + s for d in dom]
    # Outward protrusions past nominal OuterBox are tightly capped (1e-2 mm); audit grid always covers full STL extent!
    outward_tol = 1e-2
    inward_tol = max(0.05, h)
    bbox_ok = (
        all(origin[i] - outward_tol <= stl_report['bbox_min_mm'][i] <= origin[i] + inward_tol for i in range(3))
        and all(upper[i] - inward_tol <= stl_report['bbox_max_mm'][i] <= upper[i] + outward_tol for i in range(3))
    )

    verts, raw_verts_f32 = _read_binary_stl_arrays(stl_path)
    outer_skin_mask, ext_2d, inner_topo, port_openings = _audit_exterior_faces_2d(
        verts, raw_verts_f32, origin, upper, ordered_ports
    )
    non_skin_verts = verts[~outer_skin_mask]

    # Expand voxel audit domain to cover the FULL actual STL bounding box so nothing protruding can escape inspection.
    eval_origin = [min(origin[i], float(stl_report['bbox_min_mm'][i])) for i in range(3)]
    eval_upper = [max(upper[i], float(stl_report['bbox_max_mm'][i])) for i in range(3)]
    shape = tuple(max(6, int(math.ceil((eval_upper[i] - eval_origin[i]) / h))) for i in range(3))
    steps = [(eval_upper[i] - eval_origin[i]) / shape[i] for i in range(3)]
    axes = [eval_origin[i] + (np.arange(shape[i]) + 0.5) * steps[i] for i in range(3)]

    metal = _voxelize_verts(verts, eval_origin, eval_upper, shape)
    surface_hit = _mark_stl_surface_voxels(non_skin_verts, eval_origin, eval_upper, shape)

    # Derive BOTH strict (lower-bound through-connectivity) and overlap (upper-bound isolation) port face masks.
    gx, gy, gz = axes
    lo_1d = [eval_origin[d] + np.arange(shape[d], dtype=np.float64) * steps[d] for d in range(3)]
    hi_1d = [eval_origin[d] + (np.arange(shape[d], dtype=np.float64) + 1.0) * steps[d] for d in range(3)]
    strict_face_masks: list[np.ndarray] = []
    overlap_face_masks: list[np.ndarray] = []
    port_touch_list: list[np.ndarray] = []
    port_areas_mm2: list[float] = []
    allowed_ext = np.zeros(shape, dtype=bool)
    for port in ordered_ports:
        face = port['face']
        axis = _AXIS_INDEX[face[0]]
        is_max = face.endswith('_max')
        m_center: list[np.ndarray] = []
        m_strict: list[np.ndarray] = []
        m_overlap: list[np.ndarray] = []
        for d, coord in enumerate((gx, gy, gz)):
            if d == axis:
                ones = np.ones(len(coord), dtype=bool)
                m_center.append(ones)
                m_strict.append(ones)
                m_overlap.append(ones)
            else:
                lo_d, hi_d = port['ranges_mm'][d]
                m_center.append((coord >= lo_d) & (coord <= hi_d))
                m_strict.append((lo_1d[d] >= lo_d - 1e-9) & (hi_1d[d] <= hi_d + 1e-9))
                m_overlap.append((hi_1d[d] > lo_d + 1e-12) & (lo_1d[d] < hi_d - 1e-12))

        idx_face = -1 if is_max else 0
        fm_center = np.zeros(shape, dtype=bool)
        fm_strict = np.zeros(shape, dtype=bool)
        fm_overlap = np.zeros(shape, dtype=bool)
        if axis == 0:
            fm_center[idx_face, :, :] = m_center[1][:, None] & m_center[2][None, :]
            fm_strict[idx_face, :, :] = m_strict[1][:, None] & m_strict[2][None, :]
            fm_overlap[idx_face, :, :] = m_overlap[1][:, None] & m_overlap[2][None, :]
            cell_area = steps[1] * steps[2]
        elif axis == 1:
            fm_center[:, idx_face, :] = m_center[0][:, None] & m_center[2][None, :]
            fm_strict[:, idx_face, :] = m_strict[0][:, None] & m_strict[2][None, :]
            fm_overlap[:, idx_face, :] = m_overlap[0][:, None] & m_overlap[2][None, :]
            cell_area = steps[0] * steps[2]
        else:
            fm_center[:, :, idx_face] = m_center[0][:, None] & m_center[1][None, :]
            fm_strict[:, :, idx_face] = m_strict[0][:, None] & m_strict[1][None, :]
            fm_overlap[:, :, idx_face] = m_overlap[0][:, None] & m_overlap[1][None, :]
            cell_area = steps[0] * steps[1]
        strict_face_masks.append(fm_strict)
        overlap_face_masks.append(fm_overlap)
        allowed_ext |= fm_center
        open_cells = fm_center & (~metal)
        port_touch_list.append(open_cells)
        port_areas_mm2.append(float(np.count_nonzero(open_cells) * cell_area))

    seed_meta: dict[str, Any]
    if seed_a_pts_mm is not None and seed_b_pts_mm is not None:
        seed_a_raw = np.zeros(shape, dtype=bool)
        seed_b_raw = np.zeros(shape, dtype=bool)
        seed_a_coords = np.asarray(seed_a_pts_mm, dtype=np.float64).reshape(-1, 3) if np.asarray(seed_a_pts_mm).size else np.empty((0, 3))
        seed_b_coords = np.asarray(seed_b_pts_mm, dtype=np.float64).reshape(-1, 3) if np.asarray(seed_b_pts_mm).size else np.empty((0, 3))
        for pts_arr, target in ((seed_a_coords, seed_a_raw), (seed_b_coords, seed_b_raw)):
            if len(pts_arr):
                if not np.isfinite(pts_arr).all():
                    raise ValueError('Explicit seed points contain non-finite coordinates')
                for axis_d in range(3):
                    if np.any((pts_arr[:, axis_d] < origin[axis_d]) | (pts_arr[:, axis_d] > upper[axis_d])):
                        raise ValueError(
                            f'Explicit seed point lies outside OuterBox axis {axis_d} [{origin[axis_d]}, {upper[axis_d]}]'
                        )
                ix = np.clip(np.floor((pts_arr[:, 0] - eval_origin[0]) / steps[0]).astype(np.intp), 0, shape[0] - 1)
                iy = np.clip(np.floor((pts_arr[:, 1] - eval_origin[1]) / steps[1]).astype(np.intp), 0, shape[1] - 1)
                iz = np.clip(np.floor((pts_arr[:, 2] - eval_origin[2]) / steps[2]).astype(np.intp), 0, shape[2] - 1)
                target[ix, iy, iz] = True

        # Defer wall-straddling (metal & surface_hit) explicit seeds from coarse center partition to exact sub-voxel proof.
        pre_sub_voxels = 0
        pre_sub_budget = 1_000_000

        def _resolve_partition_seed(raw_mask: np.ndarray, pts_arr: np.ndarray) -> np.ndarray:
            nonlocal pre_sub_voxels
            part_mask = raw_mask & (~(metal & surface_hit))
            if np.any(part_mask & (~metal)) or not np.any(raw_mask & metal & surface_hit):
                return part_mask if np.any(part_mask) else raw_mask
            # Deduplicate parent cells before 4x micro-box check and charge all sub-voxels to total_sub_voxels budget!
            struct6_l = ndi.generate_binary_structure(3, 1)
            tmin_l = verts.min(axis=1)
            tmax_l = verts.max(axis=1)
            ns_tmin_l = non_skin_verts.min(axis=1) if len(non_skin_verts) else np.empty((0, 3))
            ns_tmax_l = non_skin_verts.max(axis=1) if len(non_skin_verts) else np.empty((0, 3))
            by_cell: dict[tuple[int, int, int], list[np.ndarray]] = {}
            for pt in pts_arr:
                ci = int(np.clip(math.floor((pt[0] - eval_origin[0]) / steps[0]), 0, shape[0] - 1))
                cj = int(np.clip(math.floor((pt[1] - eval_origin[1]) / steps[1]), 0, shape[1] - 1))
                ck = int(np.clip(math.floor((pt[2] - eval_origin[2]) / steps[2]), 0, shape[2] - 1))
                by_cell.setdefault((ci, cj, ck), []).append(pt)
            resolved = np.zeros(shape, dtype=bool)
            for (ci, cj, ck), cell_pts in by_cell.items():
                i0, i1 = max(0, ci - 1), min(shape[0], ci + 2)
                j0, j1 = max(0, cj - 1), min(shape[1], cj + 2)
                k0, k1 = max(0, ck - 1), min(shape[2], ck + 2)
                sub = 4
                sub_sh = ((i1 - i0) * sub, (j1 - j0) * sub, (k1 - k0) * sub)
                sub_vox = int(math.prod(sub_sh))
                if pre_sub_voxels + sub_vox > pre_sub_budget:
                    break
                pre_sub_voxels += sub_vox
                sub_o = [eval_origin[0] + i0 * steps[0], eval_origin[1] + j0 * steps[1], eval_origin[2] + k0 * steps[2]]
                sub_u = [eval_origin[0] + i1 * steps[0], eval_origin[1] + j1 * steps[1], eval_origin[2] + k1 * steps[2]]
                sub_st = [(sub_u[d] - sub_o[d]) / sub_sh[d] for d in range(3)]
                r_sel = (
                    (tmax_l[:, 0] >= sub_o[0] - 1e-6)
                    & (tmax_l[:, 1] >= sub_o[1] - 1e-6) & (tmin_l[:, 1] <= sub_u[1] + 1e-6)
                    & (tmax_l[:, 2] >= sub_o[2] - 1e-6) & (tmin_l[:, 2] <= sub_u[2] + 1e-6)
                )
                b_sel = (
                    (ns_tmax_l[:, 0] >= sub_o[0] - 1e-6) & (ns_tmin_l[:, 0] <= sub_u[0] + 1e-6)
                    & (ns_tmax_l[:, 1] >= sub_o[1] - 1e-6) & (ns_tmin_l[:, 1] <= sub_u[1] + 1e-6)
                    & (ns_tmax_l[:, 2] >= sub_o[2] - 1e-6) & (ns_tmin_l[:, 2] <= sub_u[2] + 1e-6)
                )
                sm = _voxelize_verts(verts[r_sel], sub_o, sub_u, sub_sh)
                sh = _mark_stl_surface_voxels(non_skin_verts[b_sel], sub_o, sub_u, sub_sh)
                sdv = (~sm) & (~sh)
                slbl, _ = ndi.label(sdv, struct6_l)
                loc_void = ~metal[i0:i1, j0:j1, k0:k1]
                rep_void = np.repeat(np.repeat(np.repeat(loc_void, sub, axis=0), sub, axis=1), sub, axis=2)
                for pt in cell_pts:
                    si = int(np.clip(math.floor((pt[0] - sub_o[0]) / sub_st[0]), 0, sub_sh[0] - 1))
                    sj = int(np.clip(math.floor((pt[1] - sub_o[1]) / sub_st[1]), 0, sub_sh[1] - 1))
                    sk = int(np.clip(math.floor((pt[2] - sub_o[2]) / sub_st[2]), 0, sub_sh[2] - 1))
                    if not sdv[si, sj, sk]:
                        continue
                    cid = int(slbl[si, sj, sk])
                    if cid <= 0:
                        continue
                    hits = np.nonzero((slbl == cid) & rep_void)
                    if len(hits[0]):
                        resolved[i0 + hits[0] // sub, j0 + hits[1] // sub, k0 + hits[2] // sub] = True
            return resolved if np.any(resolved) else raw_mask

        seed_a = _resolve_partition_seed(seed_a_raw, seed_a_coords)
        seed_b = _resolve_partition_seed(seed_b_raw, seed_b_coords)
        seed_meta = {'A': int(np.count_nonzero(seed_a_raw)), 'B': int(np.count_nonzero(seed_b_raw)), 'source': 'explicit'}
    elif bundle_dir is not None and mapping is not None:
        pre_sub_voxels = 0
        seed_a, seed_b, seed_meta = _load_bundle_seeds(bundle_dir, mapping, eval_origin, steps, shape)
        seed_a_raw = seed_a
        seed_b_raw = seed_b
        seed_meta['source'] = 'bundle_certified_gmax'
        ai, aj, ak = np.nonzero(seed_a)
        bi, bj, bk = np.nonzero(seed_b)
        seed_a_coords = np.column_stack((eval_origin[0] + (ai + 0.5) * steps[0], eval_origin[1] + (aj + 0.5) * steps[1], eval_origin[2] + (ak + 0.5) * steps[2])) if len(ai) else np.empty((0, 3))
        seed_b_coords = np.column_stack((eval_origin[0] + (bi + 0.5) * steps[0], eval_origin[1] + (bj + 0.5) * steps[1], eval_origin[2] + (bk + 0.5) * steps[2])) if len(bi) else np.empty((0, 3))
    else:
        raise ValueError('audit_shelled_stl requires either (seed_a_pts_mm, seed_b_pts_mm) or (bundle_dir, mapping)')

    exterior = np.zeros(shape, dtype=bool)
    exterior[0, :, :] = True
    exterior[-1, :, :] = True
    exterior[:, 0, :] = True
    exterior[:, -1, :] = True
    exterior[:, :, 0] = True
    exterior[:, :, -1] = True
    wrong_boundary = exterior & (~metal) & (~allowed_ext)

    partition = inspect_partition(
        metal,
        (port_touch_list[0], port_touch_list[1], port_touch_list[2], port_touch_list[3]),
        wrong_boundary,
        seed_a,
        seed_b,
    )
    surface_band = _audit_surface_band_isolation(
        verts, non_skin_verts, metal, surface_hit, bool(partition['passed']), ordered_ports, port_openings,
        strict_face_masks, overlap_face_masks, seed_a, seed_b, seed_a_raw, seed_b_raw, seed_a_coords, seed_b_coords,
        eval_origin, eval_upper, steps, shape, initial_sub_voxels=pre_sub_voxels,
    )

    voxel_vol = float(math.prod(steps))
    metal_vol = float(np.count_nonzero(metal) * voxel_vol)
    stl_vol = stl_report['signed_volume_mm3']
    vol_diff_rel = abs(metal_vol - stl_vol) / max(abs(stl_vol), 1e-12)
    reasons = list(partition['reasons'])
    reasons.extend(ext_2d['reasons'])
    reasons.extend(inner_topo['reasons'])
    reasons.extend(surface_band['reasons'])
    if not stl_report['single_closed_shell']:
        reasons.append('STL failed single_closed_shell / manifold / self-intersection gate')
    if not bbox_ok:
        reasons.append(f'STL bbox [{stl_report["bbox_min_mm"]}, {stl_report["bbox_max_mm"]}] disagrees with OuterBox [{origin}, {upper}]')

    hard_fail = (
        (not stl_report['single_closed_shell'])
        or (not bbox_ok)
        or (not ext_2d['passed'])
        or (not inner_topo['passed'])
        or (not partition['passed'])
        or (surface_band['state'] == 'fail')
    )
    if hard_fail:
        state = 'fail'
    elif surface_band['state'] == 'unresolved':
        state = 'unresolved'
    else:
        state = 'pass'

    return {
        'passed': state == 'pass',
        'state': state,
        'stl': stl_report,
        'bbox_matches_outer_box': bbox_ok,
        'exterior_faces_2d': ext_2d,
        'inner_surface_topology': inner_topo,
        'voxel_shape': list(shape),
        'voxel_steps_mm': steps,
        'voxel_metal_volume_mm3': metal_vol,
        'stl_vs_voxel_volume_rel_diff': vol_diff_rel,
        'port_open_areas_mm2': ext_2d['port_open_areas_mm2'],
        'voxel_port_open_areas_mm2': port_areas_mm2,
        'seed_summary': seed_meta,
        'partition': partition,
        'surface_band': surface_band,
        'reasons': reasons,
    }


def verify_probe_csv(
    expected_probes: list[dict[str, Any]],
    actual_csv_path: Path,
    *,
    L_ref_mm: float,
    t_min_mm: float,
    max_phase_rad: float = 0.01,
    max_grad_rel: float = 0.01,
    max_surface_frac: float = 0.02,
) -> dict[str, Any]:
    """Compare workstation nTop probe_values.csv against C++ PhasePlan truth probes."""
    L_ref = _finite_float(L_ref_mm, 'L_ref_mm')
    t_min = _finite_float(t_min_mm, 't_min_mm')
    lim_p = _finite_float(max_phase_rad, 'max_phase_rad')
    lim_j = _finite_float(max_grad_rel, 'max_grad_rel')
    lim_f = _finite_float(max_surface_frac, 'max_surface_frac')
    if L_ref <= 0.0 or t_min <= 0.0 or lim_p <= 0.0 or lim_j <= 0.0 or lim_f <= 0.0:
        raise ValueError('Probe tolerance and scale parameters must be strictly positive finite numbers')
    if not expected_probes:
        raise ValueError('expected_probes must be non-empty')

    with actual_csv_path.open('r', encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames:
            raise ValueError(f'{actual_csv_path}: missing CSV header')
        clean_header = [name.strip() for name in reader.fieldnames]
        if len(set(clean_header)) != len(clean_header):
            raise ValueError(f'{actual_csv_path}: duplicate column names in header {clean_header!r}')
        missing_cols = [col for col in _MANDATORY_PROBE_COLS if col not in clean_header]
        if missing_cols:
            raise ValueError(f'{actual_csv_path}: missing mandatory probe columns {missing_cols!r}')
        unknown_cols = [col for col in clean_header if col not in _ALLOWED_PROBE_COLS]
        if unknown_cols:
            raise ValueError(f'{actual_csv_path}: unknown probe columns {unknown_cols!r}')
        diag_present = [col for col in _OPTIONAL_DIAG_COLS if col in clean_header]
        if diag_present and len(diag_present) != len(_OPTIONAL_DIAG_COLS):
            raise ValueError(
                f'{actual_csv_path}: partial projection diagnostics {diag_present!r}; '
                f'must supply all of {list(_OPTIONAL_DIAG_COLS)} or none'
            )
        foot_present = [col for col in _OPTIONAL_FOOT_COLS if col in clean_header]
        if foot_present and len(foot_present) != len(_OPTIONAL_FOOT_COLS):
            raise ValueError(
                f'{actual_csv_path}: partial foot-point columns {foot_present!r}; '
                f'must supply both {list(_OPTIONAL_FOOT_COLS)} or neither'
            )
        rows: list[dict[str, float]] = []
        for idx, raw_row in enumerate(reader):
            if None in raw_row or any(v is None for v in raw_row.values()):
                raise ValueError(f'{actual_csv_path}: row {idx} has missing or extra columns')
            rows.append({k.strip(): float(v) for k, v in raw_row.items()})

    if len(rows) != len(expected_probes):
        raise ValueError(f'Probe row count mismatch: actual {len(rows)} vs expected {len(expected_probes)}')

    diag_checked = len(diag_present) == len(_OPTIONAL_DIAG_COLS)
    foot_checked = len(foot_present) == len(_OPTIONAL_FOOT_COLS)

    max_dp = 0.0
    max_dj_spec = 0.0
    max_dj_fro = 0.0
    max_df_frac = 0.0
    scale_j = L_ref / (2.0 * math.pi)
    violations: list[str] = []

    for i, (exp, act) in enumerate(zip(expected_probes, rows, strict=True)):
        # Validate reference probe shapes and finiteness so corrupt references cannot silently pass.
        exp_xyz = np.asarray(exp.get('xyz_mm'), dtype=np.float64)
        exp_p = np.asarray(exp.get('P'), dtype=np.float64)
        exp_j = np.asarray(exp.get('J'), dtype=np.float64)
        exp_f = _finite_float(exp.get('F'), f'expected_probes[{i}].F')
        t_loc = _finite_float(exp['T'] if 'T' in exp else t_min, f'expected_probes[{i}].T')
        if exp_xyz.shape != (3,) or exp_p.shape != (3,) or exp_j.shape != (3, 3):
            raise ValueError(f'expected_probes[{i}] has invalid xyz/P/J shape')
        if not (np.isfinite(exp_xyz).all() and np.isfinite(exp_p).all() and np.isfinite(exp_j).all() and t_loc > 0.0):
            raise ValueError(f'expected_probes[{i}] contains non-finite or non-positive reference values')

        act_xyz = np.array([act['x_mm'], act['y_mm'], act['z_mm']], dtype=np.float64)
        act_p = np.array([act['Px'], act['Py'], act['Pz']], dtype=np.float64)
        act_j = np.array(
            [
                [act['Jxx'], act['Jxy'], act['Jxz']],
                [act['Jyx'], act['Jyy'], act['Jyz']],
                [act['Jzx'], act['Jzy'], act['Jzz']],
            ],
            dtype=np.float64,
        )
        f_act = float(act['Fsolid'])
        if not (np.isfinite(act_xyz).all() and np.isfinite(act_p).all() and np.isfinite(act_j).all() and math.isfinite(f_act)):
            violations.append(f'row {i}: non-finite probe output')
            continue

        if float(np.max(np.abs(act_xyz - exp_xyz))) > 1e-4:
            violations.append(f'row {i}: probe xyz mismatch {act_xyz.tolist()} vs {exp_xyz.tolist()}')

        dp = float(np.max(np.abs(act_p - exp_p)))
        max_dp = max(max_dp, dp)

        diff_j = act_j - exp_j
        dj_spec = float(np.linalg.norm(diff_j, ord=2) * scale_j)
        dj_fro = float(np.linalg.norm(diff_j, ord='fro') * scale_j)
        max_dj_spec = max(max_dj_spec, dj_spec)
        max_dj_fro = max(max_dj_fro, dj_fro)

        df_frac = abs(f_act - exp_f) / t_loc
        max_df_frac = max(max_df_frac, df_frac)

        # Strict < max_phase_rad per Section 5.4 gate; <= for J and F ratios.
        if dp >= lim_p:
            violations.append(f'row {i}: |dP|={dp:.6g} rad >= {lim_p}')
        if dj_spec > lim_j:
            violations.append(f'row {i}: spectral |dJ|={dj_spec:.6g} > {lim_j}')
        if df_frac > lim_f:
            violations.append(f'row {i}: |dF|/T={df_frac:.6g} > {lim_f}')

        foot_near = False
        if foot_checked:
            d_val = act['d_mm']
            tf_val = act['T_foot_mm']
            if not (math.isfinite(d_val) and math.isfinite(tf_val) and tf_val > 0.0):
                violations.append(f'row {i}: invalid d_mm={d_val!r} or T_foot_mm={tf_val!r}')
                continue
            expected_f_from_foot = abs(d_val) - 0.5 * tf_val
            if abs(f_act - expected_f_from_foot) > 1e-5 * max(1.0, tf_val):
                violations.append(
                    f'row {i}: Fsolid={f_act:.6g} disagrees with |d_mm|-T_foot_mm/2={expected_f_from_foot:.6g}'
                )
            foot_near = abs(d_val) <= 0.55 * tf_val + 1e-9

        if diag_checked:
            res_val = act['residual']
            tan_val = act['tangent']
            reg_val = act['regular']
            # Native wall_at() enforces near-wall bounds iff |d| <= 0.55*T (F <= 0.05*T); optional foot columns cannot cancel it.
            near_wall = (exp_f <= 0.05 * t_loc + 1e-9) or (f_act <= 0.05 * t_loc + 1e-9) or foot_near
            if not math.isfinite(res_val) or res_val < 0.0:
                violations.append(f'row {i}: invalid residual={res_val!r} (must be finite >= 0)')
            elif near_wall and res_val > 1e-4 * t_min:
                violations.append(f'row {i}: near-wall residual={res_val:.6g} > {1e-4 * t_min:.6g}')
            if not math.isfinite(tan_val) or tan_val < 0.0:
                violations.append(f'row {i}: invalid tangent={tan_val!r} (must be finite >= 0)')
            elif near_wall and tan_val > 1e-3 * t_min:
                violations.append(f'row {i}: near-wall tangent={tan_val:.6g} > {1e-3 * t_min:.6g}')
            if not math.isfinite(reg_val) or reg_val not in (0.0, 1.0) or reg_val != 1.0:
                violations.append(f'row {i}: invalid regular={reg_val!r} (must be 1)')

    return {
        'passed': len(violations) == 0,
        'count': len(rows),
        'projection_diagnostics_checked': diag_checked,
        'max_phase_err_rad': max_dp,
        'max_grad_spectral_err_rel': max_dj_spec,
        'max_grad_fro_err_rel': max_dj_fro,
        'max_surface_err_frac': max_df_frac,
        'violations': violations[:20],
    }


def _import_verify_bundle():
    try:
        from engineering.scripts.ntop_remote import verify_sealed_v2_bundle
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from ntop_remote import verify_sealed_v2_bundle
    return verify_sealed_v2_bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Audit Route 2 STL meshes, shelled fluid partitions, and nTop probe outputs.')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_stl = sub.add_parser('audit-stl', help='Inspect binary STL watertightness, manifoldness, self-intersection, and volume')
    p_stl.add_argument('stl_path', type=Path)
    p_stl.add_argument('--require-single-shell', action='store_true', help='Require exactly 1 closed positive-volume shell')
    p_stl.add_argument('--max-si-tris', type=int, default=200_000)

    p_sh = sub.add_parser('audit-shelled-stl', help='Audit a Stage 3 shelled binary STL against a verified sealed bundle')
    p_sh.add_argument('--stl', type=Path, required=True)
    p_sh.add_argument('--bundle-dir', type=Path, required=True)
    p_sh.add_argument('--shell-mm', type=float, default=1.5)
    p_sh.add_argument('--step-mm', type=float, default=0.25)
    p_sh.add_argument('--provenance-sha256', default='')
    p_sh.add_argument('--max-si-tris', type=int, default=200_000)

    p_prb = sub.add_parser('audit-probes', help='Compare nTop probe_values.csv against a verified bundle or mapping JSON')
    p_prb.add_argument('--mapping', type=Path, default=None)
    p_prb.add_argument('--bundle-dir', type=Path, default=None)
    p_prb.add_argument('--provenance-sha256', default='')
    p_prb.add_argument('--probes-csv', type=Path, required=True)

    args = parser.parse_args(argv)
    if args.cmd == 'audit-stl':
        report = inspect_binary_stl(args.stl_path, max_self_intersection_tris=args.max_si_tris)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        ok = report['single_closed_shell'] if args.require_single_shell else report['watertight_manifold']
        return 0 if ok else 1

    if args.cmd == 'audit-shelled-stl':
        verify_sealed_v2_bundle = _import_verify_bundle()
        verified = verify_sealed_v2_bundle(args.bundle_dir, expected_provenance_sha256=args.provenance_sha256)
        mapping = verified['mapping']
        report = audit_shelled_stl(
            args.stl,
            domain_mm=mapping['domain_mm'],
            ports=mapping['ports'],
            t_shell_mm=args.shell_mm,
            step_mm=args.step_mm,
            bundle_dir=verified['bundle_dir'],
            mapping=mapping,
            max_self_intersection_tris=args.max_si_tris,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['passed'] else 1

    if args.bundle_dir is not None:
        verify_sealed_v2_bundle = _import_verify_bundle()
        mapping = verify_sealed_v2_bundle(args.bundle_dir, expected_provenance_sha256=args.provenance_sha256)['mapping']
    elif args.mapping is not None:
        mapping = json.loads(args.mapping.read_text(encoding='utf-8'))
    else:
        raise SystemExit('audit-probes requires either --bundle-dir or --mapping')

    formula = mapping['formula']
    report = verify_probe_csv(
        formula['probes'],
        args.probes_csv,
        L_ref_mm=float(mapping['fields']['L']['min_mm']),
        t_min_mm=float(formula['t_min']),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
