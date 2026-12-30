"""Trace boundary fragments on nested cells and bind them to continuous components."""

from __future__ import annotations

import math

import numpy as np

from tm1.physical_models.tpms_phase import point_blocks
from tm1.postprocess.lattice_tube import _check

HALOS = (2, 4, 8, 12, 16)


def audit():
    return dict(
        version=1,
        policy="parent_cells_and_continuous_paths",
        scope="ideal_normal_offset_v2",
        halo_schedule=list(HALOS),
        consumed=dict(refinement_voxels=0, aux_queries=0, interval_boxes=0),
        records=[],
        failures=[],
    )


def _parts(part):
    return [part["main"], *part["fragments"]]


def _complete(components):
    for kind in ("6", "26"):
        stats = components[kind]
        for code, name in enumerate(("A", "B", "S", "void")):
            group = stats[name]
            parts = _parts(group)
            if (
                not group["main"]
                or group["internal"]
                or group["mixed_roots"]
                or group["boundary_fragments"] + 1 != group["count"]
                or len(parts) != group["count"]
                or len({p["first"] for p in parts}) != len(parts)
                or sum(p["voxels"] for p in parts) != group["voxels"]
                or any(not p["touches_box"] for p in parts)
                or any(
                    p["seed_mask"] not in ((1, 2) if code == 3 else (1 << code,))
                    for p in parts
                )
            ):
                return False
            if kind == "26":

                def descriptors(table):
                    return sorted(
                        (p["first"], p["voxels"], p["bbox_mm"], p["seed_mask"])
                        for p in _parts(table)
                    )

                if descriptors(group) != descriptors(components["6"][name]):
                    return False
        if stats["void"]["count"] != stats["A"]["count"] + stats["B"]["count"]:
            return False
        if stats["void"]["voxels"] != stats["A"]["voxels"] + stats["B"]["voxels"]:
            return False
    return True


def _faces(lo, hi, start, end, shape):
    physical = escape = 0
    for d in range(3):
        for edge, outer, face in ((lo[d], start[d], 0), (hi[d], end[d], 1)):
            if edge == outer:
                bit = 1 << (2 * d + face)
                if outer == (shape[d] if face else 0):
                    physical |= bit
                else:
                    escape |= bit
    return physical, escape


def _extent(mask):
    lo, hi = [], []
    for axis in range(3):
        occupied = np.flatnonzero(
            mask.any(axis=tuple(i for i in range(3) if i != axis))
        )
        lo.append(occupied[0])
        hi.append(occupied[-1] + 1)
    return np.asarray(lo), np.asarray(hi)


def _bbox(part, h, shape):
    bounds = np.array(part["bbox_mm"])
    lo, hi = np.rint(bounds / h).astype(np.int64)
    if not np.array_equal(bounds, np.array([lo, hi]) * h) or np.any(
        (lo < 0) | (lo >= hi) | (hi > shape)
    ):
        raise ValueError("fragment_indices")
    return lo, hi


def _sample(plan, h, start, end, scale, cancel, deadline):
    from tm1.postprocess.lattice_qc import _labels

    dims = tuple(map(int, (end - start) * scale))
    axes = [
        (a + (np.arange(n) + 0.5) / scale) * step for a, n, step in zip(start, dims, h)
    ]
    labels = np.empty(dims, dtype=np.uint8)
    for sl, points in point_blocks(axes):
        _check(cancel, deadline)
        labels.reshape(-1)[sl] = _labels(plan, points, None, cancel)
    return labels


def _regions(mask):
    from scipy.ndimage import label

    return label(mask)


def _support(part, code, labels, shape, start, h):
    regions, _ = _regions(labels == code)
    pos = np.array(np.unravel_index(part["first"], shape)) - start
    if np.any((pos < 0) | (pos >= labels.shape)) or regions[tuple(pos)] == 0:
        return None
    mask = regions == regions[tuple(pos)]
    if np.count_nonzero(mask) != part["voxels"] or not mask[tuple(pos)]:
        return None
    local = np.unravel_index(int(mask.argmax()), labels.shape)
    if np.ravel_multi_index(local + start, shape) != part["first"]:
        return None
    lo, hi = _extent(mask)
    if not np.array_equal([lo + start, hi + start], _bbox(part, h, shape)):
        return None
    return mask


def _main_mask(code, labels, components, start, h, shape):
    # Points outside all secondary boxes have an unambiguous global owner.
    main = labels == code
    for part in components["6"]["ABS"[code]]["fragments"]:
        lo, hi = np.asarray(_bbox(part, h, shape)) - start
        region = tuple(
            slice(max(0, a), min(b, n)) for a, b, n in zip(lo, hi, labels.shape)
        )
        if np.all((hi > 0) & (lo < labels.shape)):
            main[region] = False
    return main


def _children(regions, mask):
    """Use positive-volume cell intersection, independent of center alignment."""
    stride = regions.shape[0] // mask.shape[0]
    values = set()
    for offset in np.ndindex((stride,) * 3):
        values.update(
            np.unique(
                regions[tuple(slice(i, None, stride) for i in offset)][mask]
            ).tolist()
        )
    return sorted(v for v in values if v)


def _point(mask, start, h, scale):
    xyz = np.array(np.unravel_index(mask.argmax(), mask.shape))
    return ((start + (xyz + 0.5) / scale) * h).tolist()


def _inspect(labels, report, attempt, cancel, deadline):
    from scipy.ndimage import label

    counts = attempt["components6"] = {}
    full = attempt["components26"] = {}
    for name in ("A", "B", "S", "void"):
        _check(cancel, deadline)
        mask = labels != 2 if name == "void" else labels == "ABS".index(name)
        for adj in (6, 26):
            roots, count = label(mask, None if adj == 6 else np.ones((3,) * 3))
            (counts if adj == 6 else full)[name] = count
            if name == "void":
                left = np.unique(roots[labels == 0])
                right = np.unique(roots[labels == 1])
                attempt[f"mixed{adj}"] = int(np.intersect1d(left, right).size)
                if adj == 6 and attempt["mixed6"]:
                    report["failures"].append("cross_flow")
            elif adj == 6:
                touching = set()
                for d in range(3):
                    touching.update(np.unique(np.take(roots, [0, -1], axis=d)).tolist())
                if len(touching - {0}) < count:
                    report["failures"].append(name + "_island")
            del roots
    return counts == full and not attempt["mixed26"]


def _round(
    plan,
    components,
    part,
    code,
    h,
    shape,
    start,
    end,
    halo,
    report,
    rec,
    waiting,
    cancel,
    deadline,
):
    coarse = _sample(plan, h, start, end, 1, cancel, deadline)
    support = _support(part, code, coarse, shape, start, h)
    if support is None:
        return "coarse_identity"
    main = _main_mask(code, coarse, components, start, h, shape)
    previous = None
    reason = None
    evidence = []
    anchors = []
    measures = []
    for scale in (2, 4):
        labels = _sample(plan, h, start, end, scale, cancel, deadline)
        attempt = dict(
            halo=halo, scale=scale, size=labels.size, physical_mask=0, escape_mask=0
        )
        rec["attempts"].append(attempt)
        if not _inspect(labels, report, attempt, cancel, deadline):
            reason = "diagonal_or_mixed"
        for i in range(3):
            roots, count = _regions(labels == i)
            sources = _children(roots, coarse == i)
            pending = waiting.pop((i, scale), [])
            for first, size in pending:
                ancestor = int(roots[tuple(first - start * scale)])
                if not ancestor:
                    return "lost_child"
                if ancestor in sources:
                    attempt.setdefault("recovered", []).append(
                        dict(
                            phase="ABS"[i],
                            first_ijk=first.tolist(),
                            voxels=size,
                            root=ancestor,
                        )
                    )
            if len(sources) != count:
                if count > 1024:
                    return "child_capacity"
                unresolved = []
                for j in range(1, count + 1):
                    if j not in sources:
                        mask = roots == j
                        first = (
                            np.asarray(np.unravel_index(mask.argmax(), mask.shape))
                            + start * scale
                        )
                        unresolved.append((first, int(np.count_nonzero(mask))))
                waiting[i, scale] = unresolved
                attempt.setdefault("unassigned", {})["ABS"[i]] = [
                    size for _, size in unresolved
                ]
                reason = "unassigned_child"
            del roots
        roots, _ = _regions(labels == code)
        matches = _children(roots, support)
        if previous is not None:
            prior, ids = previous
            relation = {str(k): _children(roots, prior == k) for k in ids}
            attempt["relation"] = relation
            if not all(relation.values()) or set(matches) != {
                v for item in relation.values() for v in item
            }:
                reason = "scale_identity"
        if not matches:
            reason = "disappeared"
            continue
        to_main = _children(roots, main)
        attempt["roots"] = matches
        attempt["reaches_main"] = reaches = sorted(set(matches) & set(to_main))
        if reaches and len(reaches) != len(matches):
            reason = "mixed_ownership"
        for match in matches:
            fine = roots == match
            lo, hi = _extent(fine)
            left, right = start + lo / scale, start + hi / scale
            physical, escape = _faces(left, right, start, end, shape)
            attempt["physical_mask"] |= physical
            attempt["escape_mask"] |= escape
            if scale == 4:
                if match not in reaches and (escape or not physical):
                    reason = "artificial_face" if escape else "no_physical_face"
                if match in reaches:
                    parent = fine.reshape(
                        tuple(v for n in coarse.shape for v in (n, scale))
                    ).any((1, 3, 5))
                    anchors.append(_point(parent & main, start, h, 1))
            evidence.append(_point(fine, start, h, scale))
        selected = np.isin(roots, matches)
        lo, hi = _extent(selected)
        measures.append(
            dict(
                scale=scale,
                voxels=int(selected.sum()),
                volume_mm3=float(selected.sum() * np.prod(h / scale)),
                bbox_mm=[
                    ((start + lo / scale) * h).tolist(),
                    ((start + hi / scale) * h).tolist(),
                ],
            )
        )
        previous = roots, matches
    if reason:
        return reason
    if not anchors and any(a["escape_mask"] for a in rec["attempts"][-2:]):
        return "artificial_face"
    # Leave a full root-box guard for the continuous enclosure.
    if not anchors:
        left, right = np.array(measures[-1]["bbox_mm"])
        width = 0.75 * plan.t_min
        if np.any((start > 0) & (left - start * h < width)) or np.any(
            (end < shape) & (end * h - right < width)
        ):
            return "cover_guard"
    rec.update(
        support_xyz_mm=_point(support, start, h, 1),
        fine_xyz_mm=evidence,
        anchors_xyz_mm=anchors,
        window_ijk=[start.tolist(), end.tolist()],
        measurements=measures,
    )
    return None


def trace(
    plan,
    components,
    shape,
    remaining,
    cancel,
    deadline,
    report,
    *,
    tile_limit=1 << 20,
    byte_limit=512 << 20,
):
    """Charge the two aligned fine grids and the integer parent grid before sampling."""
    if not _complete(components):
        report["reason"] = "incomplete_components"
        return 0, False
    h = np.asarray(plan.domain_mm) / shape
    costs = report["consumed"]
    for code, name in enumerate("ABS"):
        for part in components["6"][name]["fragments"]:
            lo, hi = _bbox(part, h, shape)
            rec = dict(
                phase=name,
                first=part["first"],
                source_bbox_ijk=[lo.tolist(), hi.tolist()],
                attempts=[],
                outcome="unresolved",
                reason="uncertified",
            )
            report["records"].append(rec)
            last = None
            waiting = {}
            for halo in HALOS:
                _check(cancel, deadline)
                start, end = np.maximum(0, lo - halo), np.minimum(shape, hi + halo)
                window = (start.tolist(), end.tolist())
                if window == last:
                    break
                last = window
                size = math.prod(map(int, end - start))
                if 64 * size > tile_limit or 64 * size * 24 + (16 << 20) > byte_limit:
                    rec["reason"] = "tile_capacity"
                    break
                if 73 * size + sum(costs.values()) > remaining:
                    rec["reason"] = "refinement_capacity"
                    break
                costs["aux_queries"] += size
                costs["refinement_voxels"] += 72 * size
                reason = _round(
                    plan,
                    components,
                    part,
                    code,
                    h,
                    shape,
                    start,
                    end,
                    halo,
                    report,
                    rec,
                    waiting,
                    cancel,
                    deadline,
                )
                if reason is None:
                    break
                rec["reason"] = reason
                if report["failures"] or reason in (
                    "coarse_identity",
                    "lost_child",
                    "child_capacity",
                ):
                    break
            if "window_ijk" not in rec:
                report["reason"] = rec["reason"]
                return costs["refinement_voxels"], False
    return costs["refinement_voxels"], True


def bind(report, components, shape, plan, graph, sites):
    """Bind each child and its parent to a strict site in the continuous graph."""
    if not graph["certified"]:
        report["reason"] = "continuous_topology_unresolved"
        return False
    h = np.asarray(plan.domain_mm) / shape
    confirmed = True
    for rec in report["records"]:
        if "window_ijk" not in rec:
            confirmed = False
            continue
        name = rec["phase"]
        phase = components["6"][name]
        part = next(p for p in phase["fragments"] if p["first"] == rec["first"])
        xyz = [rec["support_xyz_mm"], *rec["fine_xyz_mm"], *rec["anchors_xyz_mm"]]
        witnesses = [sites[(name, *pt)] for pt in xyz]
        roots = sorted({r for r, _ in witnesses})
        rec["roots"] = roots
        rec["cover_digest"] = graph["cover_digest"]
        measures = rec.pop("measurements")
        if -1 in roots:
            rec["reason"] = "uncertified_site"
        elif roots == [graph["main"][name]]:
            rec.update(
                outcome="rejoined_main",
                reason="monotone_projection_chain",
                main_anchor_xyz_mm=graph["main_anchor_xyz_mm"][name],
                endpoint_margin_lower_mm=min(v for _, v in witnesses),
                path_margin_lower_mm=graph["path_margin_lower_mm"],
            )
            continue
        elif rec["anchors_xyz_mm"] or graph["main"][name] in roots:
            rec["reason"] = "mixed_ownership"
        else:
            start, end = np.array(rec["window_ijk"])
            closed = []
            for root in roots:
                region = graph["regions"][root]
                lo, hi = np.array(region["bbox_mm"])
                if (
                    np.any((start > 0) & (lo <= np.nextafter(start * h, np.inf)))
                    or np.any((end < shape) & (hi >= np.nextafter(end * h, -np.inf)))
                    or not region["face_mask"]
                    or not region["face_radius_lower_mm"] > 0
                ):
                    break
                closed.append(
                    dict(
                        root=root,
                        face=region["face"],
                        radius_lower_mm=region["face_radius_lower_mm"],
                    )
                )
            if len(closed) == len(roots):
                rec.update(
                    outcome="clipped" if len(roots) == 1 else "split_clipped",
                    reason="closed_and_face_witnessed",
                    face_witness=closed,
                )
                part["refinements"] = measures
                continue
            rec["reason"] = "open_cover_extent"
        confirmed = False
    return confirmed
