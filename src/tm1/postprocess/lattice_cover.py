"""Certify the ideal two-sided wall on the closed core and its six physical faces."""

from __future__ import annotations

import hashlib
import json
import math
import time

import numpy as np

from tm1.physical_models._native_gateway import _native_geometry
from tm1.postprocess.lattice_tube import _check, _down, _norm_upper, _up

PHASES = "ABS"
FACES = ("x_min", "x_max", "y_min", "y_max", "z_min", "z_max")


def unresolved(reason):
    graph = dict(
        version=1,
        scope="full_box_continuous_v1",
        model="ideal_normal_offset_v2",
        certified=False,
        boxes_evaluated=0,
        max_depth=0,
        leaf_counts={},
        components_continuous={},
        unresolved_boxes=1,
        reason=reason,
    )
    if reason:
        graph["code"] = "continuous_topology_unresolved"
    return graph


def _slope(plan):
    if plan.constant_t:
        return 0.0
    bounds = []
    for d, h in enumerate(plan.steps):
        diff = _up(np.max(np.abs(np.diff(plan.t, axis=d))))
        bounds.append(_up(_up(0.5 * diff) / _down(h)))
    return float(_norm_upper(bounds))


def _main_sites(plan, components, shape):
    # The native first index uses C order, including when the scan axis changes.
    for phase in PHASES:
        part = components["6"][phase]["main"]
        if part:
            yield phase, *part["first_xyz_mm"]


def _openings(plan, ports):
    for i, port in enumerate(ports):
        axis, high = divmod(FACES.index(port["face"]), 2)
        spans = np.array(port["ranges_mm"])
        xyz = [None] * 3
        for d, extent in enumerate(plan.domain_mm):
            lo, hi = spans[d]
            if d == axis:
                v = extent if high else 0.0
                if abs(lo - v) > 1e-8 or hi != lo:
                    raise ValueError("invalid_cover_port")
                xyz[d] = [v]
            else:
                lo, hi = max(0.0, lo), min(hi, extent)
                if not hi > lo:
                    raise ValueError("invalid_cover_port")
                xyz[d] = lo + (np.arange(9) + 0.5) * ((hi - lo) / 9)
                if not (xyz[d][0] > lo and xyz[d][-1] < hi):
                    raise ValueError("invalid_cover_port")
        for x in np.stack(np.meshgrid(*xyz, indexing="ij"), axis=-1).reshape(-1, 3):
            yield i, (port["side"], *x.tolist())


def _read(rows, keys):
    header = list(map(int, rows[0]))
    n = header[8]
    if n < 1 or len(rows) != 1 + n + len(keys) + 6:
        raise ValueError("cover_incomplete")
    regions = [
        dict(
            phase=PHASES[int(v[0])],
            face_mask=int(v[1]),
            sites=int(v[2]),
            bbox_mm=[v[3:6], v[6:9]],
            face=FACES[int(v[11])] if v[1] else None,
            face_radius_lower_mm=v[10],
        )
        for v in rows[1 : n + 1]
    ]
    sites = {
        key: (int(row[0]), row[1])
        for key, row in zip(keys, rows[1 + n : -6], strict=True)
    }
    counts = {p: sum(v["phase"] == p for v in regions) for p in PHASES}
    faces = {
        name: dict(
            boxes_evaluated=int(r[0]),
            max_depth=int(r[1]),
            components={p: int(r[2 + i]) for i, p in enumerate(PHASES)},
        )
        for name, r in zip(FACES, rows[-6:], strict=True)
    }
    result = unresolved(None)
    result.update(
        boxes_evaluated=header[7],
        volume_boxes=header[0],
        max_depth=max(header[1], *(v["max_depth"] for v in faces.values())),
        leaf_counts=dict(
            zip(("D_A", "D_B", "D_S", "A_S", "B_S"), header[2:7], strict=True)
        ),
        components_continuous=counts,
        regions=regions,
        faces=faces,
        unresolved_boxes=0,
    )
    return result, sites


def _verify(graph, main_sites, ports, probes, sites):
    failures = []
    for phase, count in graph["components_continuous"].items():
        if not count:
            failures.append(phase + "_missing")
        if any(r["phase"] == phase and not r["face_mask"] for r in graph["regions"]):
            failures.append(phase + "_island")
    main, anchors, openings = {}, {}, []
    for key in main_sites:
        p = key[0]
        root, radius = sites[key]
        if root >= 0 and radius > 0:
            main[p] = root
            anchors[p] = list(key[1:])
    missing = len(main) < 3
    for i, port in enumerate(ports):
        side = port["side"]
        candidates = [
            (sites[k][1], k)
            for j, k in probes
            if j == i and sites[k][0] == main.get(side)
        ]
        if not candidates:
            missing = True
            continue
        radius, point = max(candidates)
        d = FACES.index(port["face"]) // 2
        for j in range(3):
            if j != d:
                lo, hi = port["ranges_mm"][j]
                radius = min(radius, _down(point[j + 1] - lo), _down(hi - point[j + 1]))
        if radius <= 0:
            missing = True
            continue
        openings.append(
            dict(
                port_index=i,
                side=side,
                root=main[side],
                xyz_mm=list(point[1:]),
                radius_lower_mm=float(radius),
            )
        )
    graph.update(
        main=main,
        main_anchor_xyz_mm=anchors,
        openings=openings,
        failures=failures,
        cross_flow=False,
        certified=not (failures or missing),
        reason="missing_strict_anchor"
        if missing
        else "closed_component"
        if failures
        else None,
    )
    if missing:
        graph["code"] = "continuous_topology_unresolved"
    graph["cover_digest"] = hashlib.sha256(
        json.dumps(
            graph, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("ascii")
    ).hexdigest()


def _repeat(plan, queries):
    """Reuse a translated proof only for exact binary64 subdivisions."""
    from dataclasses import replace
    from fractions import Fraction

    if not (plan.constant_k and plan.constant_t):
        return None
    L = float(plan.L.flat[0])
    length = Fraction(L)
    counts = tuple(round(v / L) for v in plan.domain_mm)
    if (
        min(counts) < 1
        or not 1 < math.prod(counts) <= 8192
        or any(n * length != v for n, v in zip(counts, plan.domain_mm))
    ):
        return None
    drift = abs(Fraction(plan.constant_k) * length - Fraction(math.tau))
    offset = _up(max(counts) * float(drift + Fraction(math.ulp(math.tau))))
    if not offset < 1e-5:
        return None
    unit = replace(plan, axes=tuple(np.linspace(0.0, L, n) for n in plan.L.shape))
    locations = []
    for row in queries:
        index = tuple(min(n - 1, math.floor(x / L)) for x, n in zip(row, counts))
        locations.append(int(np.ravel_multi_index(index, counts)))
        for i, k in enumerate(index):
            row[i] = float(Fraction(row[i]) - k * length)
            if not 0 <= row[i] <= L:
                raise ValueError("cover_translation")
    return unit, counts, L, locations, float(offset)


def _copies(counts, n, joins):
    """Join strictly incident patches only across adjacent cells in the closed box."""
    size = math.prod(counts) * n
    if size > 500_000:
        raise ValueError("cover_capacity")
    group = list(range(size))

    def root(i):
        while group[i] != i:
            group[i] = group[group[i]]
            i = group[i]
        return i

    for tile, index in enumerate(np.ndindex(counts)):
        for d, left, right in joins:
            if index[d] + 1 < counts[d]:
                a = root(tile * n + left)
                b = root((tile + math.prod(counts[d + 1 :])) * n + right)
                group[max(a, b)] = min(a, b)
    return [root(i) for i in range(size)]


def _tile(graph, sites, records, counts, L, locations):
    unit = graph["regions"]
    n = len(unit)
    joins = set()
    windows = [[] for _ in FACES]
    edges = [set() for _ in FACES]
    for row in records:
        face, axis, a, b, p = map(int, row[:5])
        if axis == -1:
            windows[face].append((a, p, row[5]))
            if face % 2:
                joins.add((face // 2, a, b))
        else:
            edges[face].add((axis, a, b))
    labels = _copies(counts, n, sorted(joins))
    groups = {}
    for tile, index in enumerate(np.ndindex(counts)):
        shift = np.asarray(index) * L
        for i, patch in enumerate(unit):
            key = labels[tile * n + i]
            lo, hi = np.asarray(patch["bbox_mm"]) + shift
            if key not in groups:
                groups[key] = dict(
                    phase=patch["phase"],
                    sites=0,
                    face_mask=0,
                    face_radius_lower_mm=0.0,
                    face=None,
                    bbox_mm=[lo, hi],
                )
            target = groups[key]
            if target["phase"] != patch["phase"]:
                raise ValueError("cover_translation")
            target["sites"] += patch["sites"]
            left, right = target["bbox_mm"]
            target["bbox_mm"] = [np.minimum(left, lo), np.maximum(right, hi)]
        for d in range(3):
            for side in (2 * d, 2 * d + 1):
                if index[d] == (counts[d] - 1 if side % 2 else 0):
                    for owner, _, radius in windows[side]:
                        r = groups[labels[tile * n + owner]]
                        r["face_mask"] |= 1 << side
                        r["face"] = FACES[side]
                        r["face_radius_lower_mm"] = radius
    for r in groups.values():
        r["bbox_mm"] = [_down(r["bbox_mm"][0]).tolist(), _up(r["bbox_mm"][1]).tolist()]
    lookup = {k: i for i, k in enumerate(groups)}
    graph["regions"] = list(groups.values())
    graph["components_continuous"] = {
        p: sum(r["phase"] == p for r in groups.values()) for p in PHASES
    }
    for face, patches in enumerate(windows):
        dims = list(counts)
        dims[face // 2] = 1
        m = len(patches)
        roots = set(_copies(tuple(dims), m, sorted(edges[face])))
        graph["faces"][FACES[face]]["components"] = {
            p: sum(patches[i % m][1] == k for i in roots) for k, p in enumerate(PHASES)
        }
    graph["tiles"] = list(counts)
    graph["represented_leaves"] = math.prod(counts) * sum(graph["leaf_counts"].values())
    for k, loc in zip(sites, locations, strict=True):
        j, margin = sites[k]
        if j >= 0:
            sites[k] = (lookup[labels[loc * n + j]], margin)


def continuous_topology(
    plan,
    proof,
    components,
    shape,
    *,
    ports=(),
    records=(),
    cancel=None,
    deadline=math.inf,
    box_limit=64_000_000,
    byte_limit=448 << 20,
    max_depth=14,
):
    """Return the continuous graph and the strict component of each requested site."""
    _check(cancel, deadline)
    if not proof["certified"]:
        return unresolved("tube_unresolved"), {}
    if not 0 < box_limit <= 64_000_000 or byte_limit < 1 << 20:
        return unresolved("cover_capacity"), {}
    tube = proof["tube"]
    mains = list(_main_sites(plan, components, shape))
    keys = dict.fromkeys(mains)
    openings = list(_openings(plan, ports))
    keys.update(dict.fromkeys(key for _, key in openings))
    for rec in records:
        if "support_xyz_mm" in rec:
            for pt in [
                rec["support_xyz_mm"],
                *rec["fine_xyz_mm"],
                *rec["anchors_xyz_mm"],
            ]:
                keys[(rec["phase"], *pt)] = None
    queries = [[*key[1:], PHASES.index(key[0])] for key in keys]
    if len(queries) > 65536:
        return unresolved("cover_capacity"), {}
    margin = float(min(plan.t_min * 1e-9, tube["min_margin_lower_mm"] * 0.25))
    bounds = [
        proof["reach_lower_mm"],
        tube["hessian_upper"],
        tube["gradient_lower"],
        _slope(plan),
        deadline - time.monotonic(),
        0.0,
        margin,
    ]
    limits = [box_limit, byte_limit, max_depth, plan.workers]
    try:
        periodic = _repeat(plan, queries)
        if periodic:
            unit, counts, L, locations, bounds[5] = periodic
            rows = _native_geometry.lattice_cover(unit, bounds, limits, queries, cancel)
            size = 7 + int(rows[0][8]) + len(keys)
            graph, sites = _read(rows[:size], keys)
            _tile(graph, sites, rows[size:], counts, L, locations)
        else:
            rows = _native_geometry.lattice_cover(plan, bounds, limits, queries, cancel)
            graph, sites = _read(rows, keys)
        graph["path_margin_lower_mm"] = margin
        _verify(graph, mains, ports, openings, sites)
        _check(cancel, deadline)
        return graph, sites
    except (OverflowError, MemoryError, ValueError) as exc:
        return unresolved(str(exc) or "cover_capacity"), {}
