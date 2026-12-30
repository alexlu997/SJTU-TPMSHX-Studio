"""Bounded geometric checks on the reconstructed core before shell attachment."""

from __future__ import annotations

from itertools import product
import math
import threading
import time

import numpy as np

from tm1.physical_models._native_gateway import _native_geometry
from tm1.physical_models.tpms_phase import TAU, point_blocks, grid_axes
from tm1.postprocess import lattice_cover, lattice_fragments
from tm1.postprocess.lattice_tube import tube_bound as _tube_bound

MAX_VOXELS = 64_000_000
OFFLINE_MAX_VOXELS = 512_000_000
OFFLINE_MAX_SECONDS = 1800.0
MAX_EXTRA = 8_000_000
OFFLINE_MAX_EXTRA = 64_000_000
MAX_RAYS = 250_000
MAX_BYTES = 512 << 20
FRONT_BYTES = 64 << 20
_PHASES = ("A", "B", "S", "void")
_LOCK = threading.Lock()


def _resolve_voxel_limit(voxel_limit, offline):
    if type(offline) is not bool:
        raise ValueError("invalid QC capacity")
    cap = OFFLINE_MAX_VOXELS if offline else MAX_VOXELS
    limit = cap if voxel_limit is None else voxel_limit
    if type(limit) is not int or not 0 < limit <= cap:
        raise ValueError("invalid QC capacity")
    return limit


def counts_for_step(domain, step):
    if not math.isfinite(step) or step <= 0 or len(domain) != 3:
        raise ValueError("invalid QC step")
    counts = []
    for d in domain:
        ratio = d / step
        if not math.isfinite(ratio) or ratio <= 0:
            raise ValueError("invalid QC extent")
        n = max(1, math.ceil(ratio - 4 * math.ulp(ratio)))
        if d / n > step + 4 * math.ulp(step):
            n += 1
        counts.append(n)
    return tuple(counts)


def sampling_plan(plan, *, voxel_limit=None, offline=False):
    voxel_limit = _resolve_voxel_limit(voxel_limit, offline)
    step = min(plan.t_min / 3, plan.L_min / 12, plan.ell_min / 12)
    shape = counts_for_step(plan.domain_mm, step)
    total = math.prod(shape)
    actual = shape
    if total > voxel_limit:
        budget = min(voxel_limit, MAX_EXTRA)
        lo, hi = step, max(plan.domain_mm)
        for _ in range(64):
            mid = 0.5 * (lo + hi)
            if math.prod(counts_for_step(plan.domain_mm, mid)) > budget:
                lo = mid
            else:
                hi = mid
        actual = counts_for_step(plan.domain_mm, hi)
    return dict(
        required_counts=[n if n < 2**53 else str(n) for n in shape],
        required_voxels=total if total < 2**53 else str(total),
        counts=list(actual),
        voxels=math.prod(actual),
        resolution_mm=[d / n for d, n in zip(plan.domain_mm, actual)],
        coverage="full_voxel" if actual == shape else "screening",
    )


def _scan(shape, order, frontier, voxel_limit=MAX_VOXELS):
    if not 0 < frontier <= FRONT_BYTES or type(voxel_limit) is not int or not 0 < voxel_limit <= OFFLINE_MAX_VOXELS:
        raise ValueError("qc_capacity")
    mod = _native_geometry.phase_module()
    if voxel_limit <= MAX_VOXELS:
        return mod.Connectivity(shape, order, frontier)
    try:
        return mod.Connectivity(shape, order, frontier, voxel_limit)
    except TypeError as exc:
        raise RuntimeError(
            "Loaded _tm1_geometry extension does not support offline 4-arg Connectivity; "
            "rebuild and publish the geometry component before running offline QC"
        ) from exc


def _unpack(scan, shape, domain):
    stats = {6: {}, 26: {}}
    h = np.array(domain) / shape
    for row in scan.finish():
        adj, phase, kind, *rest = row
        name = _PHASES[int(phase)]
        if kind == -1:
            n, total, inner, leaks, peak = map(int, rest[:5])
            stats[adj][name] = dict(
                count=n,
                voxels=total,
                internal=inner,
                mixed_roots=leaks,
                active_bytes=peak,
                main=None,
                fragments=[],
            )
            continue
        part = stats[adj][name]
        count, first, boundary, seeds = map(int, rest[:4])
        xyz = np.unravel_index(first, shape)
        info = dict(
            voxels=count,
            first=first,
            first_xyz_mm=((np.array(xyz) + 0.5) * h).tolist(),
            volume_mm3=float(count * np.prod(h)),
            touches_box=bool(boundary),
            seed_mask=seeds,
            bbox_mm=[(np.array(rest[4:7]) * h).tolist(), ((np.array(rest[7:10]) + 1) * h).tolist()],
            port_area_mm2=rest[10:14],
            port_mask=sum(1 << i for i, x in enumerate(rest[10:14]) if x > 0),
        )
        if kind == 1:
            part["main"] = info
            part["main_fraction"] = count / part["voxels"]
        else:
            part["fragments"].append(info)
    for adj in stats.values():
        for part in adj.values():
            main = part["main"]
            part["internal"] -= int(bool(main and not main["touches_box"]))
            part["boundary_fragments"] = max(0, part["count"] - 1 - part["internal"])
    return {str(k): v for k, v in stats.items()}


def _order(shape, axis):
    if axis is None:
        axis = int(np.argmax(shape))
    if axis not in (0, 1, 2):
        raise ValueError("invalid scan axis")
    return (axis, *sorted((i for i in range(3) if i != axis), key=lambda i: shape[i]))


def connectivity(
    mask,
    *,
    domain_mm=None,
    block_width=32,
    scan_axis=None,
    frontier_bytes=FRONT_BYTES,
    port_area=None,
    cancel=None,
    voxel_limit=None,
    offline=False,
):
    """Check independent A/B seeds in a supplied volume, with S encoded as 2."""
    limit = _resolve_voxel_limit(voxel_limit, offline)
    m = np.asarray(mask)
    if (
        m.ndim != 3
        or not m.size
        or m.size > limit
        or m.dtype.kind not in "iu"
        or m.min() < 0
        or m.max() > 2
        or block_width < 1
    ):
        raise ValueError("invalid QC mask")
    order = _order(m.shape, scan_axis)
    scan = _scan(m.shape, order, frontier_bytes, limit)
    if port_area is not None and np.shape(port_area) != (*m.shape, 4):
        raise ValueError("expected four port channels")
    a = m.transpose(order)
    step = min(block_width, 2**20 // math.prod(a.shape[1:]))
    if step < 1:
        raise ValueError("qc_capacity")
    for start in range(0, len(a), step):
        if cancel is not None and cancel.cancelled():
            raise RuntimeError("QC cancelled")
        block = slice(start, start + step)
        area = (
            np.empty(0)
            if port_area is None
            else np.ascontiguousarray(np.asarray(port_area).transpose((*order, 3))[block], dtype=float)
        )
        if area.size and (not np.isfinite(area).all() or area.min() < 0):
            raise ValueError("invalid port areas")
        scan.push(np.ascontiguousarray(a[block], dtype=np.uint8), area)
    return _unpack(scan, m.shape, m.shape if domain_mm is None else domain_mm)


def _states(stats, standalone=False):
    six, full = stats["6"], stats["26"]
    failures, warnings, doubts = [], [], []
    for name in "ABS":
        if not six[name]["count"]:
            failures.append(name + "_missing")
        if six[name]["internal"] or (six[name]["main"] and not six[name]["main"]["touches_box"]):
            failures.append(name + "_island")
        if six[name]["boundary_fragments"]:
            (failures if standalone else warnings).append(name + "_cut_fragments")
        if full[name]["count"] != six[name]["count"]:
            doubts.append(name + "_diagonal")
    if six["void"]["mixed_roots"]:
        failures.append("cross_flow")
    elif full["void"]["mixed_roots"]:
        doubts.append("diagonal_cross_flow")
    return failures, warnings, doubts


def inspect_mask(solid, q, **options):
    """Expose mask injection for independent reconstructions and perforation tests."""
    limit = _resolve_voxel_limit(options.get("voxel_limit"), options.get("offline", False))
    if (
        np.shape(solid) != np.shape(q)
        or np.size(q) > limit
        or not np.isfinite(q).all()
        or np.asarray(solid).dtype != bool
    ):
        raise ValueError("invalid independent mask")
    labels = np.where(solid, 2, np.asarray(q) > 0).astype(np.uint8)
    stats = connectivity(labels, **options)
    failures, warnings, doubts = _states(stats)
    # Injected opening areas use A inlet/outlet, then B inlet/outlet.
    if options.get("port_area") is not None:
        for i, side in enumerate("AABB"):
            main = stats["6"][side]["main"]
            if main is None or main["port_area_mm2"][i] <= 0:
                failures.append("port_blocked_" + str(i))
    return dict(
        components=stats,
        failures=failures,
        warnings=warnings,
        unresolved=doubts,
        state="fail" if failures else "unresolved" if doubts else "warn" if warnings else "pass",
    )


def _labels(plan, xyz, implicit, cancel):
    if implicit is None:
        data = plan.classify(xyz, cancel)
        if not data[:, 2].all():
            raise ValueError("unresolved_projection")
        q, F = data[:, 0], data[:, 1]
    else:
        q = plan.sample(xyz, walls=False, cancel=cancel)["q"]
        F = implicit(xyz)
        if not np.isfinite(F).all():
            raise ValueError("invalid implicit reconstruction")
    return np.where(F <= 0.0, 2, q > 0.0).astype(np.uint8)


def _periodic_tile(plan, shape, implicit, cancel):
    """Reuse labels only for exact repeated cells. Keep every box boundary open."""
    if implicit is not None or not plan.constant_k or not plan.constant_t:
        return None
    dims = []
    for n, d in zip(shape, plan.domain_mm):
        ratio = d / float(plan.L.flat[0])
        if not ratio.is_integer() or ratio < 1 or n % int(ratio):
            return None
        dims.append(n // int(ratio))
    if math.prod(dims) > 2**20 or dims == list(shape):
        return None
    tile = np.empty(dims, dtype=np.uint8)
    axes = [(np.arange(m) + 0.5) * (d / n) for m, d, n in zip(dims, plan.domain_mm, shape)]
    for sl, xyz in point_blocks(axes):
        tile.reshape(-1)[sl] = _labels(plan, xyz, None, cancel)
    return tile


def _openings(ports, plan, shape, order, start, local, labels, totals, implicit, cancel):
    if not ports:
        return np.empty(0)
    areas = np.zeros((*local, 4))
    h = np.array(plan.domain_mm) / shape
    for p, port in enumerate(ports):
        axis = next(i for i, v in enumerate(port["flow"]) if v)
        side = port["face"].endswith("max")
        layer = (shape[axis] - 1 if side else 0) - (start if order[0] == axis else 0)
        if not 0 <= layer < local[order.index(axis)]:
            continue
        region = [slice(None)] * 3
        region[order.index(axis)] = layer
        transverse = [d for d in order if d != axis]
        coords, widths = [], []
        for d in transverse:
            lo, hi = port["ranges_mm"][d]
            begin = start if d == order[0] else 0
            edges = np.arange(begin, begin + local[order.index(d)] + 1) * h[d]
            low, high = np.maximum(lo, edges[:-1]), np.minimum(hi, edges[1:])
            widths.append(np.maximum(0.0, high - low))
            coords.append(0.5 * (low + high))
        overlap = np.multiply.outer(*widths)
        idx = np.nonzero(overlap)
        points = np.empty((len(idx[0]), 3))
        points[:, axis] = plan.domain_mm[axis] if side else 0.0
        for d, v, i in zip(transverse, coords, idx):
            points[:, d] = v[i]
        inside = labels[tuple(region)][idx]
        face = np.empty(len(points), dtype=np.uint8)
        for j in range(0, len(points), 65536):
            sl = slice(j, j + 65536)
            face[sl] = _labels(plan, points[sl], implicit, cancel)
        weights = overlap[idx]
        totals[p] += np.bincount(face, weights=weights, minlength=3)
        areas[(*region, p)][idx] = np.where(face == inside, weights, 0.0)
    return areas


def voxel_scan(
    plan,
    shape,
    *,
    ports=(),
    block_width=32,
    scan_axis=None,
    implicit=None,
    cancel=None,
    deadline=math.inf,
    frontier_bytes=FRONT_BYTES,
    shift=None,
    voxel_limit=None,
    offline=False,
):
    limit = _resolve_voxel_limit(voxel_limit, offline)
    if len(shape) != 3 or min(shape) < 1 or math.prod(map(int, shape)) > limit or len(ports) > 4:
        raise ValueError("qc_capacity")
    order = _order(shape, scan_axis)
    scan = _scan(shape, order, frontier_bytes, limit)
    plane = math.prod(shape[i] for i in order[1:])
    width = min(block_width, 2**20 // plane)
    if width < 1:
        raise ValueError("qc_capacity")
    totals = np.zeros((len(ports), 3))
    tile = _periodic_tile(plan, shape, implicit, cancel) if shift is None else None
    h = np.array(plan.domain_mm) / shape
    for start in range(0, shape[order[0]], width):
        _check(cancel, deadline)
        end = min(start + width, shape[order[0]])
        local = (end - start, shape[order[1]], shape[order[2]])
        if tile is not None:
            indices = [
                (np.arange(n) + (start if i == 0 else 0)) % tile.shape[a]
                for i, (a, n) in enumerate(zip(order, local))
            ]
            labels = tile.transpose(order)[np.ix_(*indices)]
        else:
            axes = [
                (np.arange(n) + (start if i == 0 else 0) + (0.5 if shift is None else shift[a])) * h[a]
                for i, (a, n) in enumerate(zip(order, local))
            ]
            labels = np.empty(local, dtype=np.uint8)
            for sl, xyz in point_blocks(axes):
                _check(cancel, deadline)
                labels.reshape(-1)[sl] = _labels(plan, xyz[:, np.argsort(order)], implicit, cancel)
        areas = _openings(ports, plan, shape, order, start, local, labels, totals, implicit, cancel)
        scan.push(labels, areas)
    stats = _unpack(scan, shape, plan.domain_mm)
    results = []
    for i, port in enumerate(ports):
        side = port["side"]
        k = int(side == "B")
        main = stats["6"][side]["main"]
        results.append(
            dict(
                side=side,
                role=port["role"],
                face=port["face"],
                own_mm2=float(totals[i, k]),
                opposite_mm2=float(totals[i, 1 - k]),
                solid_mm2=float(totals[i, 2]),
                connected_mm2=main["port_area_mm2"][i] if main else 0.0,
            )
        )
    return stats, results


def _refine_fragments(plan, components, shape, remaining, cancel, deadline, *, tile_limit=1 << 20, report=None,
                      byte_limit=MAX_BYTES):
    details = lattice_fragments.audit() if report is None else report
    used, ready = lattice_fragments.trace(plan, components, shape, remaining, cancel, deadline, details,
                        tile_limit=tile_limit, byte_limit=byte_limit)
    if not ready or details["failures"]:
        return used, False
    if not details["records"]:
        return used, True
    proof = _tube_bound(plan, cancel, deadline, byte_limit=byte_limit)
    graph, sites = lattice_cover.continuous_topology(
        plan, proof, components, shape, records=details["records"], cancel=cancel, deadline=deadline,
        byte_limit=byte_limit,
    )
    return used, lattice_fragments.bind(details, components, shape, plan, graph, sites)


def _check(cancel, deadline):
    if cancel is not None and cancel.cancelled():
        raise RuntimeError("QC cancelled")
    if time.monotonic() > deadline:
        raise ValueError("qc_timeout")


_LIMITS = {
    "period_error": (0.05, 0.10),
    "condition": (1.15, 1.30),
    "determinant": ((0.85, 1.15), (0.65, 1.4)),
    "row_cosine": (0.10, 0.20),
    "rotation_deg": (10.0, 20.0),
}


def _severity(name, values):
    if name == "determinant":
        return np.maximum(1 - values, (values - 1) * 0.35 / 0.4)
    return values


def _state(name, lo, hi):
    warning, failure = _LIMITS[name]
    if name == "determinant":
        if lo < failure[0] or hi > failure[1]:
            return "fail"
        return "warn" if lo < warning[0] or hi > warning[1] else "pass"
    return "fail" if hi > failure else "warn" if hi > warning else "pass"


def jacobian_metrics(J, L):
    """Use rows for phase gradients. Report normalized singular values in descending order."""
    B = np.asarray(J) * np.asarray(L)[..., None, None] / TAU
    norms = np.linalg.norm(B, axis=-1)
    unit = B / np.maximum(norms[..., None], 1e-100)
    singular = np.linalg.svd(B, compute_uv=False)
    diagonal = np.diagonal(B, axis1=-2, axis2=-1)
    angle = np.diagonal(unit, axis1=-2, axis2=-1)
    dots = (unit @ np.swapaxes(unit, -1, -2))[..., [0, 0, 1], [1, 2, 2]]
    return dict(
        period_error=np.max(np.abs(1 / np.maximum(norms, 1e-100) - 1), axis=-1),
        determinant=np.linalg.det(B),
        condition=singular[..., 0] / np.maximum(singular[..., 2], 1e-100),
        row_cosine=np.abs(dots).max(axis=-1),
        rotation_deg=np.rad2deg(np.arccos(np.clip(angle.min(axis=-1), -1, 1))),
        deviation=np.linalg.norm(B - np.eye(3), axis=(-1, -2)) / math.sqrt(3),
        stretch=norms,
        axial=diagonal,
        singular=singular,
    )


def _control_net(plan, cells):
    # A cubic corner has one value and three slopes. All mixed data are zero.
    bits = np.indices((4, 4, 4)).reshape(3, -1).T
    offset = bits // 2
    weights = np.choose(bits, [0.0, 1.0, -1.0, 0.0]) * np.array(plan.steps) / 3
    indices = tuple(cells[:, i, None] + offset[:, i] for i in range(3))
    net = plan.P[indices] + np.einsum("nkij,kj->nki", plan.J[indices], weights)
    return net.reshape(-1, 4, 4, 4, 3), plan.L[indices].reshape(-1, 4, 4, 4)


def _split_net(net, axis):
    p = np.moveaxis(net, axis, 0)
    a, b, c = (p[:-1] + p[1:]) / 2
    d, e = (a + b) / 2, (b + c) / 2
    f = (d + e) / 2
    return tuple(np.moveaxis(np.stack(q), 0, axis) for q in ((p[0], a, d, f), (f, e, c, p[3])))


def _uncertain(net, lengths, h, level, *, warning=False):
    """Enclose normalized gradient rows, singular values, determinant and direction."""
    diff = [np.diff(net, axis=1 + i) * (3 / h[i]) for i in range(3)]
    low, high = (np.stack([fn(d, axis=(1, 2, 3)) for d in diff], axis=-1) for fn in (np.min, np.max))
    lo = lengths.min(axis=(1, 2, 3))[:, None, None] / TAU
    hi = lengths.max(axis=(1, 2, 3))[:, None, None] / TAU
    low, high = np.minimum(low * lo, low * hi), np.maximum(high * lo, high * hi)
    center, radius = (high + low) / 2, (high - low) / 2
    spread = np.linalg.norm(radius, axis=(1, 2))
    sigma = np.linalg.svd(center, compute_uv=False)
    smin = sigma - spread[:, None]
    smax = sigma + spread[:, None]
    norms_min = np.linalg.norm(np.maximum(np.abs(center) - radius, 0), axis=2)
    norms_max = np.linalg.norm(np.abs(center) + radius, axis=2)
    p, cond, det, dot, angle = [v[0 if warning else 1] for v in _LIMITS.values()]
    bad = (
        (norms_min.min(axis=1) < 1 / (1 + p))
        | (norms_max.max(axis=1) > 1 / (1 - p))
        | (smin[:, 2] * cond < smax[:, 0])
        | (np.linalg.det(center) <= 0)
        | (smin.prod(axis=1) < det[0])
        | (smax.prod(axis=1) > det[1])
    )
    gram = center @ center.transpose(0, 2, 1)
    cross = np.abs(center) @ radius.transpose(0, 2, 1)
    err = cross + cross.transpose(0, 2, 1) + radius @ radius.transpose(0, 2, 1)
    for i in range(3):
        j = (i + 1) % 3
        bad |= np.abs(gram[:, i, j]) + err[:, i, j] > dot * norms_min[:, i] * norms_min[:, j]
        off = np.delete(np.abs(center[:, i]) + radius[:, i], i, axis=1)
        bad |= np.linalg.norm(off, axis=1) > math.tan(math.radians(angle)) * low[:, i, i]
    if not level or not bad.any():
        return int(bad.sum())
    # Recompute the trilinear L control net in the same cubic basis.
    net, lengths = net[bad], lengths[bad]
    count = 0
    for sides in product(range(2), repeat=3):
        child, size = net, lengths
        for i, side in enumerate(sides):
            child = _split_net(child, i + 1)[side]
            size = _split_net(size, i + 1)[side]
        count += _uncertain(child, size, h / 2, level - 1, warning=warning)
        if count:
            break
    return count


def _interval_check(plan, cancel, deadline, warning):
    if plan.constant_k:
        return 0
    shape = tuple(n - 1 for n in plan.L.shape)
    for start in range(0, math.prod(shape), 1024):
        _check(cancel, deadline)
        indices = np.arange(start, min(start + 1024, math.prod(shape)))
        cells = np.stack(np.unravel_index(indices, shape), axis=1)
        net, lengths = _control_net(plan, cells)
        for axis in (1, 2, 3):
            v = np.moveaxis(lengths, axis, 0)
            v[1], v[2] = (2 * v[0] + v[3]) / 3, (v[0] + 2 * v[3]) / 3
        count = _uncertain(net, lengths, np.array(plan.steps), 4, warning=warning)
        if count:
            return count
    return 0


def _probe_grids(plan):
    if plan.constant_k:
        yield (np.zeros(1),) * 3, True
        return
    axes = plan.axes
    mid = [(v[1:] + v[:-1]) * 0.5 for v in axes]
    yield axes, False
    yield mid, False
    for d in range(3):
        yield [a if i == d else mid[i] for i, a in enumerate(axes)], False
    # Equal volume weights on a regular mesh.
    yield (
        [
            np.stack([m - h / math.sqrt(12), m + h / math.sqrt(12)], axis=1).ravel()
            for m, h in zip(mid, plan.steps)
        ],
        True,
    )


def distortion(plan, *, cancel=None, deadline=math.inf):
    names = list(_LIMITS)
    hist = {name: np.zeros(65537, dtype=np.int64) for name in names}
    lower = dict.fromkeys(names, math.inf)
    upper = dict.fromkeys(names, -math.inf)
    worst = dict.fromkeys(names, -math.inf)
    xyz, observed = {}, {}
    other = {k: [np.full(3, math.inf), np.full(3, -math.inf)] for k in ("axial", "stretch", "singular")}
    over = dict.fromkeys(names, 0)
    period = np.zeros(3)
    deviation = 0.0
    count = volume = 0
    for axes, weighted in _probe_grids(plan):
        for _, points in point_blocks(axes, 16384):
            _check(cancel, deadline)
            sample = plan.sample(points, walls=False, cancel=cancel)
            m = jacobian_metrics(sample["J"], sample["L"])
            count += len(points)
            if weighted:
                volume += len(points)
            deviation = max(deviation, float(m["deviation"].max()))
            period = np.maximum(period, np.max(np.abs(1 / np.maximum(m["stretch"], 1e-100) - 1), axis=0))
            for key, values in other.items():
                values[0] = np.minimum(values[0], m[key].min(axis=0))
                values[1] = np.maximum(values[1], m[key].max(axis=0))
            for name in names:
                v = m[name]
                if not np.isfinite(v).all():
                    raise ValueError("nonfinite Jacobian")
                lo, hi = float(v.min()), float(v.max())
                lower[name], upper[name] = min(lo, lower[name]), max(hi, upper[name])
                severity = _severity(name, v)
                i = int(np.argmax(severity))
                if severity[i] > worst[name]:
                    worst[name] = float(severity[i])
                    observed[name] = float(v[i])
                    xyz[name] = points[i].tolist()
                if weighted:
                    scale = 1000 if name == "rotation_deg" else 10000
                    bins = np.rint(np.clip(v * scale, 0, 65536)).astype(int)
                    hist[name] += np.bincount(bins, minlength=65537)
                    threshold = _LIMITS[name][0]
                    violation = (
                        ((v < threshold[0]) | (v > threshold[1])) if name == "determinant" else v > threshold
                    )
                    over[name] += int(violation.sum())
    checks = {}
    for name in names:
        state = _state(name, lower[name], upper[name])
        p95 = np.searchsorted(np.cumsum(hist[name]), 0.95 * volume)
        scale = 1000 if name == "rotation_deg" else 10000
        checks[name] = dict(
            state=state,
            code=name,
            observed=observed[name],
            minimum=lower[name],
            maximum=upper[name],
            limit=list(_LIMITS[name]),
            unit="deg" if name == "rotation_deg" else "1",
            worst_xyz_mm=xyz[name],
            worst_cell=[min(n - 2, int(x / h)) for x, h, n in zip(xyz[name], plan.steps, plan.L.shape)],
            coverage="phase_cells",
            resolution_mm=list(plan.steps),
            uncertainty=0.5 / scale,
            reason_zh={"pass": "满足相位畸变限值。", "warn": "畸变偏高，请复核。", "fail": "畸变越限。"}[
                state
            ],
            p95=float(p95 / scale),
            warning_fraction=over[name] / volume,
        )
    states = {v["state"] for v in checks.values()}
    uncertain = 0 if "fail" in states else _interval_check(plan, cancel, deadline, states == {"pass"})
    return dict(
        checks=checks,
        samples=count,
        unresolved_count=uncertain,
        period_error_by_axis=period.tolist(),
        normalized_frobenius_max=deviation,
        **{k: [v.tolist() for v in pair] for k, pair in other.items()},
    )


def _implicit_tube_bound(plan, cancel, deadline):
    """Prove separation with tangent balls. Taylor bounds apply to any second foot.

    At q=0 both carriers have |p|² >= 2-3*delta². For a Hessian bound H,
    |n(y).(z-y)| <= H*|z-y|²/(2*Gmin) for every other zero z. Thus
    Gmin/H bounds the reach from below and opposite normal offsets cannot
    approach more closely than the sum of their radii.
    """
    diamond = plan.topology == "Diamond"
    phase_min = math.sqrt(max(0.0, 2 - (3 if diamond else 1) * plan.delta**2))
    phase_hess = 3 * math.sqrt(2) if diamond else math.sqrt(2) + 2
    sigma_min = sigma_max = plan.constant_k
    hessian = 0.0
    if not plan.constant_k:
        shape = tuple(n - 1 for n in plan.L.shape)
        steps = np.asarray(plan.steps)
        deviation = np.zeros((3, 3))
        hess = np.zeros((3, 3, 3))
        for start in range(0, math.prod(shape), 1024):
            _check(cancel, deadline)
            cells = np.stack(
                np.unravel_index(np.arange(start, min(start + 1024, math.prod(shape))), shape), axis=1
            )
            net, _ = _control_net(plan, cells)
            for b in range(3):
                derivative = np.diff(net, axis=b + 1) * (3 / steps[b])
                deviation[:, b] = np.maximum(
                    deviation[:, b], np.abs(derivative - plan.k0 * np.eye(3)[b]).max(axis=(0, 1, 2, 3))
                )
                for c in range(3):
                    second = np.diff(derivative, axis=c + 1) * ((2 if b == c else 3) / steps[c])
                    hess[:, b, c] = np.maximum(hess[:, b, c], np.abs(second).max(axis=(0, 1, 2, 3)))
        # Outside the box, a normal derivative is a bicubic H interpolant on the face.
        for b in range(3):
            for c in range(3):
                if c == b:
                    continue
                diff = np.abs(np.diff(plan.J[..., b], axis=c)).max(axis=(0, 1, 2))
                deviation[:, c] += 1.5 * plan.radius * diff / steps[c]
                hess[:, c, c] += 6 * plan.radius * diff / steps[c] ** 2
                d = 3 - b - c
                mixed = np.abs(np.diff(np.diff(plan.J[..., b], axis=c), axis=d)).max(axis=(0, 1, 2))
                hess[:, c, d] += 2.25 * plan.radius * mixed / (steps[c] * steps[d])
        delta = float(np.linalg.norm(deviation, 2))
        sigma_min, sigma_max = max(0.0, plan.k0 - delta), plan.k0 + delta
        hessian = math.sqrt(6 if diamond else 3) * float(np.linalg.norm(hess))
    reach = phase_min * sigma_min / (phase_hess * sigma_max**2 + hessian)
    return dict(
        reach_lower_mm=reach,
        certified=bool(reach > 0.5 * plan.radius),
        clearance_lower_mm=plan.t_min if reach > 0.5 * plan.radius else None,
    )


def _thin_region_roots(plan, threshold, cancel, deadline, limit=2048):
    """Locate genuine mid-surface crossings inside cells where t reaches or drops below threshold."""
    if limit <= 0 or plan.constant_t:
        return np.empty((0, 3), dtype=float)
    shape = plan.t.shape
    cell_min = np.minimum.reduce(
        [plan.t[a : a + shape[0] - 1, b : b + shape[1] - 1, c : c + shape[2] - 1] for a, b, c in product((0, 1), repeat=3)]
    )
    hits = np.argwhere(cell_min <= threshold)
    if not len(hits):
        return np.empty((0, 3), dtype=float)
    order = np.argsort(cell_min[hits[:, 0], hits[:, 1], hits[:, 2]])
    chosen = hits[order[:64]]
    grid = np.indices((6,) * 3).reshape(3, -1).T * 0.2
    indices = np.arange(216).reshape(6, 6, 6)
    edges = np.concatenate(
        [np.stack((v[:-1].ravel(), v[1:].ravel()), axis=1) for v in (np.moveaxis(indices, d, 0) for d in range(3))]
    )
    spans_list = []
    for i, j, k in chosen:
        _check(cancel, deadline)
        lo = np.array([plan.axes[0][i], plan.axes[1][j], plan.axes[2][k]], dtype=float)
        hi = np.array([plan.axes[0][i + 1], plan.axes[1][j + 1], plan.axes[2][k + 1]], dtype=float)
        nodes = lo[None, :] + grid * (hi - lo)[None, :]
        sampled = plan.sample(nodes, walls=False, cancel=cancel)
        q, t_val = sampled["q"], sampled["t"]
        crosses = (q[edges[:, 0]] < 0) != (q[edges[:, 1]] < 0)
        eligible = edges[crosses]
        if not len(eligible):
            continue
        mid_t = 0.5 * (t_val[eligible[:, 0]] + t_val[eligible[:, 1]])
        pick = eligible[np.argsort(mid_t)[:32]]
        spans_list.append(nodes[pick])
    if not spans_list:
        return np.empty((0, 3), dtype=float)
    spans = np.concatenate(spans_list)[:limit]
    roots = []
    for start in range(0, len(spans), 8192):
        _check(cancel, deadline)
        a, b = spans[start : start + 8192].transpose(1, 0, 2)
        neg = plan.sample(a, walls=False, cancel=cancel)["q"] < 0
        for _ in range(24):
            mid = (a + b) * 0.5
            signs = plan.sample(mid, walls=False, cancel=cancel)["q"] < 0
            a, b = np.where((signs == neg)[:, None], mid, a), np.where((signs == neg)[:, None], b, mid)
        roots.append((a + b) * 0.5)
    pts = np.unique(np.vstack(roots), axis=0)
    check = plan.sample(pts, walls=False, cancel=cancel)
    g_mag = np.linalg.norm(check["g"], axis=1)
    ok = (g_mag > plan.eps_g) & (np.abs(check["q"]) / np.maximum(g_mag, plan.eps_g) < 1e-6 * plan.t_min)
    return pts[ok][:limit]


def _middle_points(plan, cancel, deadline, *, required=None):
    # Use five intervals to avoid repeated quarter-period zeros in the carrier.
    D = np.array(plan.domain_mm)
    cells = counts_for_step(D, plan.L_min)
    n = math.prod(cells)
    if n > np.iinfo(np.intp).max:
        raise ValueError("qc_capacity")
    widths = D / cells
    grid = np.indices((6,) * 3).reshape(3, -1).T * 0.2
    indices = np.arange(216).reshape(6, 6, 6)
    edges = np.concatenate(
        [
            np.stack((v[:-1].ravel(), v[1:].ravel()), axis=1)
            for v in (np.moveaxis(indices, d, 0) for d in range(3))
        ]
    )
    # A zero can enter and leave a face with no sign change on its edges.
    corners = np.stack(
        [indices[i : i + 5, j : j + 5, k : k + 5].ravel() for i, j, k in product((0, 1), repeat=3)], axis=1
    )
    half_diagonal = float(np.linalg.norm(widths) / 10)
    center_checks = hidden = 0
    budget_cells = min(n, MAX_RAYS // 32)
    chosen = np.linspace(0, n - 1, budget_cells, dtype=np.int64)
    points, groups = [], []
    for s in range(0, len(chosen), 128):
        _check(cancel, deadline)
        ids = chosen[s : s + 128]
        origins = np.stack(np.unravel_index(ids, cells), axis=1) * widths
        nodes = origins[:, None, :] + grid * widths
        sampled = plan.sample(nodes.reshape(-1, 3), walls=False, cancel=cancel)
        q = sampled["q"].reshape(len(ids), -1)
        crosses = (q[:, edges[:, 0]] < 0) != (q[:, edges[:, 1]] < 0)
        gradient = sampled["g"].reshape(len(ids), -1, 3)
        corner_q = q[:, corners]
        same = (corner_q.min(axis=2) >= 0) | (corner_q.max(axis=2) < 0)
        candidate = same & (np.max(abs(corner_q), axis=2) <= 2 * plan.g_max * half_diagonal)
        ii, jj = np.nonzero(candidate)
        centers = nodes[ii, corners[jj, 0]] + 0.1 * widths
        center_checks += len(centers)
        extra = {}
        if len(centers):
            center_q = plan.sample(centers, walls=False, cancel=cancel)["q"]
            for r in np.flatnonzero((center_q < 0) != (corner_q[ii, jj, 0] < 0)):
                i, j = ii[r], jj[r]
                extra.setdefault(i, []).append([nodes[i, corners[j, 0]], centers[r]])
                hidden += 1
        for i, group in enumerate(ids):
            eligible = edges[crosses[i]]
            if not len(eligible) and i not in extra:
                continue
            mid = nodes[i, eligible].mean(axis=1)
            inside = np.min(np.minimum(mid, D - mid), axis=1) > plan.radius
            ids_in = np.flatnonzero(inside)
            ids_cut = np.flatnonzero(~inside)
            count = min(max(24, 32 - len(ids_cut)), len(ids_in))
            pick = eligible[
                np.r_[
                    ids_in[np.linspace(0, len(ids_in) - 1, count, dtype=int)],
                    ids_cut[np.linspace(0, len(ids_cut) - 1, min(32 - count, len(ids_cut)), dtype=int)],
                ]
            ]
            if count:
                # The largest normal turn is a curvature candidate.
                gs = gradient[i, eligible[ids_in]]
                ns = gs / np.maximum(np.linalg.norm(gs, axis=2, keepdims=True), plan.eps_g)
                bend = eligible[ids_in[np.argmin(np.sum(ns[:, 0] * ns[:, 1], axis=1))]]
                if not np.any(np.all(pick == bend, axis=1)):
                    pick[0] = bend
            spans = nodes[i, pick]
            if i in extra:
                spans = np.concatenate([extra[i], spans])[:32]
            points.append(spans)
            groups.extend([group] * len(spans))
    if not points:
        raise ValueError("no_interface")
    spans = np.concatenate(points)
    group = np.asarray(groups)
    roots = []
    for start in range(0, len(spans), 8192):
        _check(cancel, deadline)
        a, b = spans[start : start + 8192].transpose(1, 0, 2)
        neg = plan.sample(a, walls=False, cancel=cancel)["q"] < 0
        for _ in range(24):
            mid = (a + b) * 0.5
            signs = plan.sample(mid, walls=False, cancel=cancel)["q"] < 0
            a, b = np.where((signs == neg)[:, None], mid, a), np.where((signs == neg)[:, None], b, mid)
        roots.append((a + b) * 0.5)
    # Target the thinnest nodes, the largest phase residual and the clipped corners.
    index = [int(np.argmin(plan.t)), int(np.argmin(plan.L)), int(np.argmax(plan.t))]
    for a in range(3):
        diff = plan.J[..., a, :].copy()
        diff[..., a] -= TAU / plan.L
        index.append(int(np.argmax(np.linalg.norm(diff, axis=-1))))
    coords = np.stack([v[i] for v, i in zip(plan.axes, np.unravel_index(index, plan.L.shape))], axis=1)
    seeds = np.vstack((coords, np.array(list(product(*((0.0, d) for d in D))))))
    probes = plan.sample(seeds, cancel=cancel)
    feet = probes["foot"]
    in_band = (
        probes["resolved"]
        & (np.abs(probes["d"]) < plan.radius * (1.0 - 1e-12))
        & (probes["residual"] < 1e-6 * plan.t_min)
        & np.all((feet >= 0) & (feet <= D), axis=1)
    )
    cand_feet = np.unique(feet[in_band], axis=0)
    if len(cand_feet):
        f_eval = plan.sample(cand_feet, walls=False, cancel=cancel)
        f_mag = np.linalg.norm(f_eval["g"], axis=1)
        valid_feet = (f_mag > plan.eps_g) & (
            np.abs(f_eval["q"]) / np.maximum(f_mag, plan.eps_g) < 1e-6 * plan.t_min
        )
        extra = cand_feet[valid_feet][: MAX_RAYS - len(group)]
    else:
        extra = np.empty((0, 3), dtype=float)
    budget = max(0, MAX_RAYS - len(group) - len(extra))
    thin_threshold = max(float(plan.t.min()) * (1.0 + 1e-9), float(required or 0.0))
    thin_extra = _thin_region_roots(plan, thin_threshold, cancel, deadline, limit=min(2048, budget))
    if len(thin_extra):
        extra = np.unique(np.vstack([extra, thin_extra]) if len(extra) else thin_extra, axis=0)[: MAX_RAYS - len(group)]
    return (
        np.vstack([*roots, extra]) if len(extra) else np.vstack(roots),
        np.r_[group, np.full(len(extra), -1, dtype=int)],
        n,
        dict(same_sign_center_checks=center_checks, hidden_crossings=hidden),
    )


def _normal_roots(plan, xyz, normal, t, sign, implicit, cancel):
    direction = normal * sign
    D = np.array(plan.domain_mm)
    edge = np.where(direction > 0, D - xyz, -xyz)
    limit = np.min(
        np.divide(edge, direction, out=np.full_like(direction, np.inf), where=direction != 0), axis=1
    )
    clipped = limit < t / 2

    def value(s):
        points = np.clip(xyz + s[:, None] * direction, 0, D)
        if implicit is not None:
            return implicit(points)
        data = plan.classify(points, cancel)
        if not data[:, 2].all():
            raise ValueError("unresolved_projection")
        return data[:, 1]

    lo = np.zeros(len(t))
    hi = t.copy()
    last = value(lo)
    count = np.zeros(len(t), dtype=int)
    for i in range(1, 9):
        s = np.minimum(limit, t * i / 8)
        current = value(s)
        change = (current > 0) != (last > 0)
        first = change & (count == 0)
        lo[first] = t[first] * (i - 1) / 8
        hi[first] = s[first]
        count += change
        last = current
    clipped |= (count == 0) & (limit < 0.51 * t)
    for _ in range(13):
        mid = (lo + hi) / 2
        positive = value(mid) > 0
        lo, hi = np.where(positive, lo, mid), np.where(positive, mid, hi)
    dist = (lo + hi) / 2
    return dist, xyz + dist[:, None] * direction, clipped, count


def _clearance(plan, a, b, implicit, cancel):
    from scipy.spatial import cKDTree
    from scipy.optimize import minimize

    distances, near = cKDTree(b).query(a)
    i = int(np.argmin(distances))
    start = np.r_[a[i], b[near[i]]]

    def equal(x):
        pts = x.reshape(2, 3)
        return implicit(pts) if implicit is not None else plan.classify(pts, cancel)[:, 1]

    def distance(x):
        return float(np.sum((x[:3] - x[3:]) ** 2))

    refined = minimize(
        distance,
        start,
        method="SLSQP",
        bounds=[(0, d) for d in plan.domain_mm] * 2,
        constraints={"type": "eq", "fun": equal},
        options={"ftol": 1e-13, "maxiter": 40},
    )
    if refined.success and np.max(np.abs(equal(refined.x))) < plan.t_min * 1e-5:
        q = plan.sample(refined.x.reshape(2, 3), walls=False, cancel=cancel)["q"]
        if q[0] < 0 < q[1] and distance(refined.x) < distance(start):
            start = refined.x
    return math.sqrt(distance(start)), start.reshape(2, 3).tolist()


def thickness(plan, *, implicit=None, min_wall_mm=None, cancel=None, deadline=math.inf, _proof=None):
    if min_wall_mm is not None and (
        type(min_wall_mm) not in (int, float) or not math.isfinite(min_wall_mm) or min_wall_mm <= 0
    ):
        raise ValueError("invalid process limit")
    _check(cancel, deadline)
    proof = _tube_bound(plan, cancel, deadline) if _proof is None else _proof
    required = max(0.98 * plan.t_min, min_wall_mm or 0.0)
    y, groups, total, middle = _middle_points(plan, cancel, deadline, required=required)
    clipped = missing = multiple = 0
    curvature = 0.0
    g_min = math.inf
    rows, measured = [], []
    for start in range(0, len(y), 4096):
        _check(cancel, deadline)
        points = y[start : start + 4096]
        sample = plan.sample(points, walls=False, cancel=cancel)
        g, t = sample["g"], sample["t"]
        mag = np.linalg.norm(g, axis=1)
        g_min = min(g_min, float(mag.min()))
        if g_min <= plan.eps_g:
            raise ValueError("critical_middle_surface")
        if float(np.max(np.abs(sample["q"]) / np.maximum(mag, plan.eps_g))) > 1e-4 * plan.t_min:
            raise ValueError("non_midsurface_seed")
        normal = g / mag[:, None]
        proj = np.eye(3) - normal[:, :, None] * normal[:, None, :]
        step = 1e-5 * plan.t_min
        for side in (-1, 1):
            hess = np.stack(
                [
                    (plan.sample(points + side * e, walls=False, cancel=cancel)["g"] - g) / (step * side)
                    for e in np.eye(3) * step
                ],
                axis=2,
            )
            principal = np.linalg.eigvalsh(proj @ ((hess + hess.transpose(0, 2, 1)) * 0.5) @ proj)
            curvature = max(curvature, float(np.max(np.max(abs(principal), axis=1) * t / (2 * mag))))
        left, right = (_normal_roots(plan, points, normal, t, sign, implicit, cancel) for sign in (-1, 1))
        cut = left[2] | right[2]
        miss = ((left[3] == 0) | (right[3] == 0)) & ~cut
        multi = (left[3] > 1) | (right[3] > 1)
        clipped += int(cut.sum())
        missing += int(miss.sum())
        multiple += int(multi.sum())
        good = ~(cut | miss | multi)
        measured.append(groups[start : start + len(points)][good])
        rows.append(
            np.concatenate((left[1], right[1], points, np.stack((left[0], right[0], t), axis=1)), axis=1)[
                good
            ]
        )
    data = np.concatenate(rows)
    if not len(data):
        raise ValueError("no_uncut_normal")
    widths = data[:, 9] + data[:, 10]
    rel = np.abs(widths / data[:, 11] - 1)
    min_index, worst = int(np.argmin(widths)), int(np.argmax(rel))
    if implicit is None and plan.constant_t and proof["certified"]:
        # A paired normal attains the global lower bound. This also avoids
        # loading a second BLAS runtime for a constant-thickness specimen.
        clearance = plan.constant_t
        pair = data[min_index, :6].reshape(2, 3).tolist()
    else:
        clearance, pair = _clearance(plan, data[:, :3], data[:, 3:6], implicit, cancel)
    uncertainty = 2e-4 * plan.t_min
    valid_groups = np.concatenate(measured)
    covered = int((np.unique(valid_groups[valid_groups >= 0], return_counts=True)[1] >= 16).sum())
    numerical = min(clearance, float(widths.min()))
    if implicit is not None:
        proof = dict(proof, certified=False, clearance_lower_mm=None)
    lower = proof["clearance_lower_mm"]
    lower_certified = bool(proof["certified"] and lower is not None and lower >= required)
    fail = curvature >= 1 or missing or multiple or rel[worst] > 0.05 or numerical + uncertainty < required
    unresolved = (numerical - uncertainty < required) and not lower_certified
    if min_wall_mm is not None and implicit is None and not lower_certified:
        unresolved = True
    state = (
        "fail"
        if fail
        else "unresolved"
        if unresolved
        else "warn"
        if curvature >= 0.7
        or rel[worst] > 0.02
        or covered < total
        or (not proof["certified"] and implicit is None)
        else "pass"
    )
    return dict(
        state=state,
        code="wall_thickness",
        observed=float(rel[worst]),
        limit=[0.02, 0.05],
        unit="1",
        worst_xyz_mm=data[worst, 6:9].tolist(),
        coverage="normal_rays",
        resolution_mm=step,
        uncertainty=uncertainty,
        reason_zh="未给工艺下限，采用设计下界的 98%。" if min_wall_mm is None else "已计入工艺下限。",
        min_normal_mm=float(widths.min()),
        min_normal_xyz_mm=data[min_index, 6:9].tolist(),
        halves_mm=data[min_index, 9:11].tolist(),
        min_clearance_mm=clearance,
        clearance_pair_mm=pair,
        min_required_mm=required,
        uncertainty_mm=uncertainty,
        unresolved_count=int(unresolved),
        rays=len(y),
        clipped=clipped,
        missing=missing,
        multiple=multiple,
        cell_coverage=covered / total,
        cells_without_16_uncut_rays=total - covered,
        **middle,
        max_curvature_ratio=curvature,
        min_gradient=g_min,
        **proof,
    )


def _reference(plan, stats, sample, cancel):
    from tm1.physical_models.tpms_geometry import _C_from_tL

    # Compare the two rules on identical physical points.
    counts = tuple(min(40, n) for n in sample["counts"])
    axes = [(np.arange(n) + 0.5) * (d / n) for n, d in zip(counts, plan.domain_mm)]
    old = new = 0
    for _, xyz in point_blocks(axes):
        s = plan.sample(xyz, cancel=cancel)
        threshold = _C_from_tL(plan.topology, s["t"] / s["L"])
        old += int((np.abs(s["q"]) <= threshold).sum())
        new += int((s["F"] <= 0).sum())
    y = np.asarray(stats["min_normal_xyz_mm"]).reshape(1, 3)
    normal = plan.sample(y, walls=False, cancel=cancel)["g"]
    normal /= np.linalg.norm(normal)
    halves = []
    for side in (-1, 1):
        lo, hi = 0.0, plan.radius
        for i in range(22):
            r = hi if i == 0 else (lo + hi) / 2
            s = plan.sample(y + normal * (r * side), walls=False, cancel=cancel)
            if side * s["q"][0] > _C_from_tL(plan.topology, s["t"][0] / s["L"][0]):
                hi = r
            elif not i:
                return dict(volume_fraction_delta=(new - old) / math.prod(counts), thickness_delta_mm=None)
            else:
                lo = r
        halves.append(hi)
    return dict(
        volume_fraction_delta=(new - old) / math.prod(counts),
        sample_counts=list(counts),
        thickness_delta_mm=stats["min_normal_mm"] - sum(halves),
        at_xyz_mm=y.ravel().tolist(),
    )


def _available_bytes():
    import os

    if os.name == "nt":
        import ctypes

        info = (ctypes.c_uint64 * 8)()
        info[0] = ctypes.sizeof(info)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
            return info[2]
    elif hasattr(os, "sysconf"):
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return None


def quality_check(
    plan,
    *,
    ports=(),
    block_width=32,
    scan_axis=None,
    min_wall_mm=None,
    standalone=False,
    voxel_limit=None,
    byte_limit=MAX_BYTES,
    cancel=None,
    seconds=None,
    refinement=None,
    calibrated=True,
    offline=False,
):
    resolved_voxel_limit = _resolve_voxel_limit(voxel_limit, offline)
    max_seconds = OFFLINE_MAX_SECONDS if offline else 60.0
    resolved_seconds = max_seconds if seconds is None else seconds
    if type(resolved_seconds) not in (int, float) or not math.isfinite(resolved_seconds) or resolved_seconds < 0:
        raise ValueError("invalid QC timeout")
    sample = sampling_plan(plan, voxel_limit=resolved_voxel_limit, offline=offline)
    result = dict(
        version=2,
        scope="core_before_shell",
        continuous_topology=lattice_cover.unresolved("not_checked"),
        fragment_audit=lattice_fragments.audit(),
        port_scope="openings" if ports else "not_supplied",
        manifold_seal="not_modelled",
        sampling=sample,
        coverage=sample["coverage"],
        export_allowed=False,
        state="unresolved",
        core="unresolved",
        boundary="unresolved",
        failures=[],
        warnings=[],
        unresolved=[],
    )
    plan_bytes = sum(v.nbytes for v in (plan.L, plan.t, plan.P, plan.J))
    capacity = plan_bytes + (320 << 20)
    work_bytes = byte_limit - plan_bytes - (64 << 20)
    available = _available_bytes()
    if available is not None:
        work_bytes = min(work_bytes, available - plan_bytes - (64 << 20))
    if (
        not 0 < byte_limit <= MAX_BYTES
        or capacity > byte_limit
        or (available is not None and available < capacity)
        or not _LOCK.acquire(False)
    ):
        result["unresolved"].append("qc_capacity")
        result["continuous_topology"] = lattice_cover.unresolved("qc_capacity")
        result["coverage"] = "unresolved"
        return result
    deadline = time.monotonic() + min(max_seconds, resolved_seconds)
    try:
        _check(cancel, deadline)
        failures, warnings, doubts = result["failures"], result["warnings"], result["unresolved"]
        if (
            plan.P[0, 0, 0].any()
            or not np.isfinite(plan.J).all()
            or max(plan.residuals) > 1e-11
            or (plan.constant_k and not np.all(plan.J == plan.constant_k * np.eye(3)))
        ):
            result.update(state="fail", core="fail", coverage="unresolved")
            failures.append("invalid_phase_evidence")
            return result
        if refinement is not None:
            result["refinement"] = refinement
            if not refinement["passed"]:
                failures.append("phase_interpolation")
        d = result["distortion"] = distortion(plan, cancel=cancel, deadline=deadline)
        for name, v in d["checks"].items():
            if v["state"] == "fail":
                failures.append(name)
            elif v["state"] == "warn":
                warnings.append(name)
        if d["unresolved_count"]:
            doubts.append("interval_distortion")
        if failures or doubts:
            result.update(state="fail" if failures else "unresolved", coverage="unresolved")
            result["core"] = result["state"]
            return result
        proof = _tube_bound(plan, cancel, deadline, byte_limit=work_bytes)
        shape = sample["counts"]
        stats, openings = voxel_scan(
            plan,
            shape,
            ports=ports,
            block_width=block_width,
            scan_axis=scan_axis,
            cancel=cancel,
            deadline=deadline,
            voxel_limit=resolved_voxel_limit,
            offline=offline,
        )
        bad, cut, uncertain = _states(stats, standalone)
        refined = 0
        extra_budget = OFFLINE_MAX_EXTRA if offline else MAX_EXTRA
        tile_limit = (16 << 20) if offline else (1 << 20)
        audit = result["fragment_audit"]
        if sample["coverage"] == "full_voxel":
            failures.extend(bad)
            while (
                uncertain
                and refined + 8 * math.prod(shape) <= extra_budget
                and shape[0] < 4 * sample["counts"][0]
            ):
                for i, opening in enumerate(openings):
                    code = "port_blocked_" + str(i)
                    if min(opening["own_mm2"], opening["connected_mm2"]) <= 0 and code not in failures:
                        failures.append(code)
                shape = [2 * n for n in shape]
                refined += math.prod(shape)
                stats, openings = voxel_scan(
                    plan,
                    shape,
                    ports=ports,
                    block_width=block_width,
                    scan_axis=scan_axis,
                    cancel=cancel,
                    deadline=deadline,
                    voxel_limit=resolved_voxel_limit,
                    offline=offline,
                )
                bad, cut, uncertain = _states(stats, standalone)
                failures.extend(code for code in bad if code not in failures)
        else:
            warnings.append("screening")
            result["continuous_topology"] = lattice_cover.unresolved("screening")
            uncertain.extend(bad)
        result.update(
            components=stats,
            ports=openings,
            refinement_voxels=refined,
            checked_counts=shape,
            frontier_bytes=sum(stats[a][p]["active_bytes"] for a in ("6", "26") for p in ("A", "void")),
        )
        doubts.extend(uncertain)
        warnings.extend(cut)
        for i, p in enumerate(openings):
            blocked = "port_blocked_" + str(i)
            if min(p["own_mm2"], p["connected_mm2"]) <= 0 and blocked not in failures:
                failures.append(blocked)
            if p["opposite_mm2"] > 0.0:
                warnings.append("port_exposed_" + str(i))
        valid = sample["coverage"] == "full_voxel" and not (failures or doubts)
        if valid and cut:
            added, ready = lattice_fragments.trace(
                plan, stats, shape, extra_budget - refined, cancel, deadline,
                tile_limit=tile_limit, report=audit, byte_limit=work_bytes,
            )
            result["refinement_voxels"] += added
            failures.extend(dict.fromkeys(audit["failures"]))
            if not ready and not failures:
                doubts.append("boundary_fragment_extent")
        wall = result["wall"] = thickness(
            plan, min_wall_mm=min_wall_mm, cancel=cancel, deadline=deadline, _proof=proof
        )
        if wall["state"] == "fail":
            failures.append("wall_thickness")
        elif wall["state"] == "unresolved":
            doubts.append("wall_thickness")
        elif wall["state"] == "warn":
            warnings.append("wall_thickness")
        if valid and not failures:
            graph, sites = lattice_cover.continuous_topology(
                plan, proof, stats, shape, ports=ports, records=audit["records"],
                cancel=cancel, deadline=deadline, byte_limit=work_bytes,
                box_limit=min(MAX_VOXELS, resolved_voxel_limit - sample["voxels"]),
            )
            result["continuous_topology"] = graph
            failures.extend(graph.get("failures", []))
            if not graph["certified"]:
                doubts.append("continuous_topology_unresolved")
                if graph["reason"] == "qc_timeout":
                    doubts.append("qc_timeout")
            if cut and not lattice_fragments.bind(audit, stats, shape, plan, graph, sites):
                if "boundary_fragment_extent" not in doubts and not failures:
                    doubts.append("boundary_fragment_extent")
            if graph["certified"]:
                for phase in "ABS":
                    if graph["components_continuous"][phase] > 1:
                        code = phase + "_cut_fragments"
                        if standalone:
                            failures.append(code)
                        elif code not in warnings:
                            warnings.append(code)
                            cut.append(code)
            if any(r["outcome"] == "rejoined_main" for r in audit["records"]):
                warnings.append("fragment_rejoined_main")
        result["boundary"] = (
            "fail"
            if any(k.startswith("port_blocked") or k.endswith("_cut_fragments") for k in failures)
            else "warn"
            if cut or any(k.startswith("port_exposed") for k in warnings)
            else "pass"
        )
        if calibrated:
            result["threshold_comparison"] = _reference(plan, wall, sample, cancel)
        _check(cancel, deadline)
        internal_warnings = [k for k in warnings if not k.startswith("port_exposed") and k not in cut]
        result["core"] = (
            "fail" if failures else "unresolved" if doubts else "warn" if internal_warnings else "pass"
        )
        result["state"] = "fail" if failures else "unresolved" if doubts else "warn" if warnings else "pass"
        if doubts:
            result["coverage"] = "unresolved"
        result["export_allowed"] = not (failures or doubts) and result["continuous_topology"]["certified"]
        return result
    except (ValueError, MemoryError, OverflowError) as exc:
        result.update(state="unresolved", core="unresolved", coverage="unresolved", export_allowed=False)
        code = "qc_capacity" if isinstance(exc, (MemoryError, OverflowError)) else str(exc)
        if result["continuous_topology"]["reason"] == "not_checked":
            result["continuous_topology"] = lattice_cover.unresolved(code)
        if code in ("nonfinite_tube", "invalid_tube_grid", "invalid_constant_phase"):
            result["unresolved"].append("continuous_topology_unresolved")
        if code not in result["unresolved"]:
            result["unresolved"].append(code)
        return result
    finally:
        _LOCK.release()


class ImplicitGrid:
    """Evaluate the explicit trilinear point-map contract."""

    def __init__(self, axes, values):
        self.axes = tuple(axes)
        self.values = np.asarray(values, dtype=float)
        if (
            len(self.axes) != 3
            or self.values.shape != tuple(map(len, self.axes))
            or self.values.size > 1_000_000
            or not np.isfinite(self.values).all()
        ):
            raise ValueError("invalid implicit field")
        self.scale = []
        for axis in self.axes:
            if (
                len(axis) < 2
                or axis[-1] <= 0
                or not np.array_equal(axis, np.linspace(0, axis[-1], len(axis)))
            ):
                raise ValueError("invalid implicit axis")
            self.scale.append((len(axis) - 1) / axis[-1])

    def __call__(self, points):
        p = np.clip(points * self.scale, 0, np.asarray(self.values.shape) - 1)
        idx = np.minimum(p.astype(np.intp), np.asarray(self.values.shape) - 2)
        r = p - idx
        out = np.zeros(len(points))
        for bits in product((0, 1), repeat=3):
            weights = np.prod(np.where(bits, r, 1 - r), axis=1)
            out += weights * self.values[tuple((idx + bits).T)]
        return out


def implicit_requirements(plan, qc, counts=None):
    absolute = tuple(1 + n for n in counts_for_step(plan.domain_mm, plan.t_min / 3))
    lower = qc.get("wall", {}).get("clearance_lower_mm")
    step = min(plan.t_min / 3, (lower or plan.t_min) / 3, plan.L_min / 12, plan.ell_min / 12)
    required = tuple(1 + n for n in counts_for_step(plan.domain_mm, step))
    n = math.prod(required)
    requested = counts is not None
    reasons = []
    if requested and (
        not isinstance(counts, (tuple, list))
        or len(counts) != 3
        or any(type(k) is not int or k < 2 for k in counts)
    ):
        raise ValueError("invalid implicit grid")
    if n > 1_000_000:
        reasons.append(
            f"隐式场至少需 {' × '.join(map(str, required))} 点，共 {n:,} 点，超过 1,000,000 点上限。"
        )
    if lower is None or qc["coverage"] != "full_voxel" or qc["core"] != "pass" or not qc["export_allowed"]:
        reasons.append("芯体检查或最薄净距下界不足。")
    if requested and math.prod(counts) > 1_000_000:
        reasons.append("所选隐式图点数超限。")
    if requested and any(
        c < r or d / (c - 1) > step + 4 * math.ulp(step) for c, r, d in zip(counts, required, plan.domain_mm)
    ):
        reasons.append("至少一个方向的隐式图步长过大。")
    estimated = math.prod(counts) * 100 if requested else 0
    return dict(
        requested=requested,
        eligible=False,
        absolute_minimum_counts=[v if v < 2**53 else str(v) for v in absolute],
        required_counts=[v if v < 2**53 else str(v) for v in required],
        required_points=str(n) if n >= 2**53 else n,
        over_limit=n > 1_000_000,
        allowed_step_mm=step,
        requested_counts=list(counts) if requested else None,
        actual_step_mm=[d / (c - 1) for d, c in zip(plan.domain_mm, counts)] if requested else None,
        estimated_bytes=str(estimated) if estimated >= 2**53 else estimated,
        reasons_zh=reasons,
        qc=dict(state="not_checked"),
    )


def _signature(components, shape):
    def location(part):
        return (
            tuple((int(a == 0), int(abs(b - d) < 1e-9)) for (a, b, d) in zip(*part["bbox_mm"], shape)),
            part["port_mask"],
            part["seed_mask"],
        )

    return [
        (
            v["count"],
            v["internal"],
            v["mixed_roots"],
            location(v["main"]) if v["main"] else None,
            sorted(location(p) for p in v["fragments"]),
        )
        for adj in ("6", "26")
        for v in components[adj].values()
    ]


def _implicit_clearance(plan, grid, qc, cancel, deadline):
    """Enclose both sides of every active trilinear cell.

    A zero is a convex combination of its eight lifted corners (x,F).
    For each intermediate zero y of q, its opposite tangent ball of radius
    r excludes all eight corners by at least their distance to q=0. The
    weighted position variance is at most sum(h²)/4. Apply Jensen to the
    squared distances to the ball center, then subtract r. This also
    bounds nonlocal pairs because the segment between sides crosses q=0.
    """
    # The interpolation correction needs a uniform radius at every active corner.
    uniform = _implicit_tube_bound(plan, cancel, deadline)
    if not uniform["certified"]:
        return None
    reach = min(uniform["reach_lower_mm"], qc["wall"]["tube"]["global_reach_lower_mm"])
    if not reach > plan.radius / 2:
        return None
    radius = min(reach, plan.radius)
    values = grid.values
    corners = [
        tuple(slice(i, n - 1 + i) for i, n in zip(bits, values.shape)) for bits in product((0, 1), repeat=3)
    ]
    minimum, maximum = (values[corners[0]].copy() for _ in range(2))
    for c in corners[1:]:
        np.minimum(minimum, values[c], out=minimum)
        np.maximum(maximum, values[c], out=maximum)
    active = (minimum <= 0.0) & (maximum >= 0.0)
    needed = np.zeros_like(values, dtype=bool)
    for c in corners:
        needed[c] |= active
    signs = np.zeros_like(values, dtype=np.int8)
    loss = 0.0
    for sl, xyz in point_blocks(grid.axes, 32768):
        _check(cancel, deadline)
        use = needed.ravel()[sl]
        if not use.any():
            continue
        w = plan.sample(xyz[use], cancel=cancel)
        exact = w["F"]
        # Correct q along its recovered normal. The Hessian bound limits
        # both the correction (2*residual) and the change of normal.
        error = 6 * w["residual"] + 2 * w["tangent"] + 1e-12
        distance = np.abs(w["d"])
        if (
            np.any(distance + error >= reach)
            or np.any(distance < error)
            or np.any(w["residual"] > 0.01 * reach)
            or not w["resolved"].all()
        ):
            return None
        loss = max(loss, float(np.max(error + np.abs(exact - values.ravel()[sl][use]))))
        signs.ravel()[sl][use] = np.sign(w["q"]).astype(np.int8)
    for c in corners[1:]:
        if np.any(active & (signs[c] != signs[corners[0]])):
            return None
    variance = sum(a[1] ** 2 for a in grid.axes) / 4
    return 2 * (math.sqrt(max(0.0, (radius + 0.5 * plan.t_min - loss) ** 2 - variance)) - radius)


def check_implicit(plan, grid, qc, ports=(), *, cancel=None, min_wall_mm=None, deadline=math.inf):
    if not _LOCK.acquire(False):
        return dict(state="unresolved", reason_zh="已有芯体质检任务在运行。")
    try:
        return _check_implicit(
            plan,
            grid,
            qc,
            ports,
            cancel=cancel,
            min_wall_mm=min_wall_mm,
            deadline=min(deadline, time.monotonic() + 60.0),
        )
    finally:
        _LOCK.release()


def _check_implicit(plan, grid, qc, ports, *, cancel, min_wall_mm, deadline):
    """Check all staggered sublattices. Check edge roots in both directions."""
    axes, field = grid.axes, grid.values
    counts = tuple(n - 1 for n in field.shape)
    required = implicit_requirements(plan, qc, list(field.shape))
    if required["reasons_zh"] or tuple(x[-1] for x in axes) != plan.domain_mm:
        raise ValueError("invalid implicit grid or QC coverage")
    safe = min(plan.t_min, qc["wall"]["clearance_lower_mm"])
    limit = 0.02 * safe
    worst = 0.0
    voxel, ports_csv = voxel_scan(plan, counts, ports=ports, implicit=grid, cancel=cancel, deadline=deadline)
    reference, ports_ref = voxel_scan(plan, counts, ports=ports, cancel=cancel, deadline=deadline)

    def signature(s):
        return _signature(s, plan.domain_mm)

    def port_masks(rows):
        return [[p[k] > 0 for k in ("own_mm2", "opposite_mm2", "connected_mm2")] for p in rows]

    if (
        signature(voxel) != signature(reference)
        or signature(voxel) != signature(qc["components"])
        or port_masks(ports_csv) != port_masks(ports_ref)
        or _states(voxel)[0]
        or _states(voxel)[2]
    ):
        return dict(state="fail", reason_zh="隐式图改变了连通性、边角残片或开口归属。")
    # Include all shifted half-step samples without allocating a doubled volume.
    mid = tuple(0.5 * (v[:-1] + v[1:]) for v in axes)
    tested = 0
    for shift in product(range(2), repeat=3):
        if not any(shift):
            continue
        shifted = tuple((a, b)[i] for i, a, b in zip(shift, axes, mid))
        for _, pts in point_blocks(shifted):
            _check(cancel, deadline)
            close = grid(pts)
            data = plan.classify(pts, cancel)
            exact = data[:, 1]
            tested += len(pts)
            zone = (abs(exact) < limit) | (abs(close) < limit) | ((exact > 0) != (close > 0))
            if not data[:, 2].all():
                return dict(state="fail", reason_zh="偏移网格存在未收敛的法向投影。")
            if zone.any():
                worst = max(worst, float(np.abs(exact[zone] - close[zone]).max()))
    intersections = 0
    for d in range(3):
        a, b = np.moveaxis(field, d, 0)[:-1], np.moveaxis(field, d, 0)[1:]
        index = np.nonzero((a > 0) != (b > 0))
        fraction = a[index] / (a[index] - b[index])
        coords = np.moveaxis(np.stack(index), 0, 1)
        order = [d, *(i for i in range(3) if i != d)]
        for j in range(0, len(coords), 65536):
            _check(cancel, deadline)
            sl = slice(j, j + 65536)
            start = coords[sl][:, np.argsort(order)] * np.array(required["actual_step_mm"])
            direction = np.eye(3)[d] * required["actual_step_mm"][d]
            x = start + fraction[sl, None] * direction
            samples = plan.sample(x, cancel=cancel)
            if not samples["resolved"].all():
                return dict(state="fail", reason_zh="交点投影未收敛。")
            # Transport to the exact wall along the recovered normal, then evaluate the CSV there.
            foot = samples["foot"]
            g = plan.sample(foot, walls=False, cancel=cancel)["g"]
            normal = g / np.linalg.norm(g, axis=1)[:, None]
            ref = foot + normal * (0.5 * samples["T"] * np.sign(samples["q"]))[:, None]
            valid = np.all((ref >= 0) & (ref <= plan.domain_mm), axis=1)
            worst = max(
                worst, float(np.abs(samples["F"]).max()), float(np.abs(grid(ref[valid])).max(initial=0))
            )
            intersections += len(x)
    wall = thickness(plan, implicit=grid, min_wall_mm=min_wall_mm, cancel=cancel, deadline=deadline)
    lower = _implicit_clearance(plan, grid, qc, cancel, deadline)
    wall.update(clearance_lower_mm=lower, certified=lower is not None)
    if lower is None or lower < wall["min_required_mm"]:
        wall.update(unresolved_count=1, state="unresolved" if wall["state"] != "fail" else "fail")
    ok = wall["state"] == "pass" and worst <= limit and intersections > 0
    return dict(
        state="pass" if ok else "fail",
        normal_check=wall,
        max_surface_error_mm=worst,
        surface_limit_mm=limit,
        shifted_samples=tested,
        edge_roots=intersections,
        ports=ports_csv,
        reason_zh="仅供未加壳建模。" if ok else "隐式重建未通过统一净距、壁厚或零面检查，可重新预览 14 件包。",
    )


def prepare_implicit(plan, qc, counts=None, ports=(), *, cancel=None, min_wall_mm=None):
    result = implicit_requirements(plan, qc, counts)
    if not result["requested"] or result["reasons_zh"]:
        return result, None
    if not _LOCK.acquire(False):
        result["reasons_zh"].append("已有芯体质检任务在运行。")
        return result, None
    try:
        return _implicit_grid(plan, counts, result, qc, ports, cancel, min_wall_mm)
    finally:
        _LOCK.release()


def _implicit_grid(plan, counts, result, qc, ports, cancel, min_wall_mm):
    axes = grid_axes(plan.domain_mm, counts)
    values = np.empty(counts)
    deadline = time.monotonic() + 60.0
    try:
        for sl, xyz in point_blocks(axes):
            _check(cancel, deadline)
            data = plan.classify(xyz, cancel)
            if not data[:, 2].all():
                raise ValueError("unresolved projection")
            values.reshape(-1)[sl] = data[:, 1]
        grid = ImplicitGrid(axes, values)
        verdict = _check_implicit(
            plan, grid, qc, ports, cancel=cancel, min_wall_mm=min_wall_mm, deadline=deadline
        )
    except (ValueError, MemoryError, OverflowError) as exc:
        verdict = dict(state="unresolved", reason_zh=f"隐式图未通过检查，{exc}")
    result["qc"] = verdict
    result["eligible"] = verdict["state"] == "pass"
    if not result["eligible"]:
        result["reasons_zh"].append(verdict["reason_zh"])
        return result, None
    values.flags.writeable = False
    for a in axes:
        a.flags.writeable = False
    return result, grid
