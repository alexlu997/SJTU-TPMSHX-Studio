"""Physical gradient limits for continuous proposals and saved decisions."""

from __future__ import annotations

from dataclasses import dataclass
import math
from numbers import Real

import numpy as np

from tm1.data_types.numeric_inputs import reject_boolean
from tm1.physical_models.continuous_field import (
    bernstein_pieces,
    decision_bounds,
    from_decision_vector,
)

KIND = "spline_gradient_v1"
POLICY = "gradient_feasible_v1"


def normalize_smoothness(value):
    if (
        not isinstance(value, dict)
        or value.get("kind") != KIND
        or len(value) < 2
        or value.keys() - {"kind", "max_grad_L", "max_grad_t"}
    ):
        raise ValueError("invalid spline_gradient_v1 settings")
    result = {"kind": KIND}
    for key in ("max_grad_L", "max_grad_t"):
        if key in value:
            g = value[key]
            if isinstance(g, bool) or not isinstance(g, Real) or not math.isfinite(g) or g <= 0:
                raise ValueError("gradient limits must be finite positive numbers")
            result[key] = float(g)
    return result


@dataclass(frozen=True)
class Edge:
    field: str
    i: int
    j: int
    distance_mm: float
    limit: float


def control_edges(spec, domain_m, smoothness):
    limits = normalize_smoothness(smoothness)
    nx, ny, nz = (spec.get("n_ctrl_" + key, default) for key, default in zip("xyz", (4, 4, 1)))
    symmetric = spec.get("symmetric_y", True)
    if not isinstance(symmetric, bool):
        raise ValueError("invalid mirror flag")
    lengths = np.asarray(reject_boolean(domain_m), dtype=float) * 1000
    if (
        lengths.shape not in ((2,), (3,))
        or len(lengths) < (3 if "n_ctrl_z" in spec else 2)
        or not np.all(np.isfinite(lengths) & (lengths > 0))
    ):
        raise ValueError("invalid control domain")
    bounds(spec)
    half = (ny + 1) // 2 if symmetric else ny
    index = np.arange(nx * half * nz).reshape(nx, half, nz)
    if symmetric:
        index = index[:, np.minimum(np.arange(ny), np.arange(ny)[::-1])]
    edges = {}
    for axis, count in enumerate(index.shape):
        if count == 1:
            continue
        d = float(lengths[axis]) / (count - 1)
        pairs = np.moveaxis(index, axis, 0)
        for first, second in zip(pairs[:-1].flat, pairs[1:].flat):
            if first != second:
                pair = tuple(sorted((int(first), int(second))))
                edges[pair] = min(edges.get(pair, d), d)
    return tuple(
        Edge(f, i + offset, j + offset, d, limits["max_grad_" + f])
        for f, offset in (("L", 0), ("t", nx * half * nz))
        if "max_grad_" + f in limits
        for (i, j), d in sorted(edges.items())
    )


def bounds(spec):
    return tuple(
        np.asarray(v, dtype=float)
        for v in decision_bounds(**{k: v for k, v in spec.items() if k != "spline_order"})
    )


def normalized_rows(edges, lower, upper):
    """Return sparse rows for a greater-than-or-equal constraint on active variables."""
    lo, hi = (np.asarray(reject_boolean(a), dtype=float) for a in (lower, upper))
    if lo.ndim != 1 or lo.shape != hi.shape or not np.all(np.isfinite([lo, hi])) or np.any(hi < lo):
        raise ValueError("invalid proposal bounds")
    span = hi - lo
    active = np.cumsum(span > 0) - 1
    rows = []
    for e in edges:
        for sign in (1.0, -1.0):
            rhs = -e.limit * e.distance_mm - sign * (lo[e.j] - lo[e.i])
            entries = [(active[i], s * span[i]) for i, s in ((e.j, sign), (e.i, -sign)) if span[i]]
            if sum(max(0.0, c) for _, c in entries) < rhs:
                raise ValueError("smoothness_infeasible")
            if sum(min(0.0, c) for _, c in entries) >= rhs:
                continue
            ids, coefficients = zip(*entries)
            rows.append((np.array(ids, dtype=np.int64), np.array(coefficients), float(rhs)))
    return rows


def botorch_rows(edges, lower, upper):
    import torch

    return [
        (
            torch.as_tensor(i, dtype=torch.long, device="cpu"),
            torch.as_tensor(c, dtype=torch.float64, device="cpu"),
            rhs,
        )
        for i, c, rhs in normalized_rows(edges, lower, upper)
    ]


def gradient_certificate(field, name):
    """Bound the Euclidean gradient with degree-elevated Bernstein vectors."""
    controls = getattr(field, name + "_ctrl")
    ndim = controls.ndim
    if np.ptp(controls) == 0:
        return 0.0, [0] * ndim
    breaks, b = bernstein_pieces(field, name)
    squared = np.zeros_like(b)
    for i, knots in enumerate(breaks):
        axis = ndim + i
        p = b.shape[axis] - 1
        if not p:
            continue
        width = np.diff(knots).reshape([-1 if d == i else 1 for d in range(b.ndim)])
        derivative = p * np.diff(b, axis=axis) / width
        t = (np.arange(p + 1) / p).reshape([-1 if d == axis else 1 for d in range(b.ndim)])
        raised = t * np.take(derivative, np.maximum(0, np.arange(p + 1) - 1), axis=axis) + (1 - t) * np.take(
            derivative, np.minimum(p - 1, np.arange(p + 1)), axis=axis
        )
        squared += raised**2
    worst = np.unravel_index(np.argmax(squared), squared.shape)
    upper = math.sqrt(squared[worst])
    if not math.isfinite(upper):
        raise ValueError("invalid spline gradient bound")
    return upper, list(map(int, worst[:ndim]))


def slope_penalty(controls_mm, domain_m, smoothness):
    """Return the sum of mean squared edge slopes and its control gradient."""
    limits = normalize_smoothness(smoothness)
    controls = np.asarray(reject_boolean(controls_mm), dtype=float)
    lengths = np.asarray(reject_boolean(domain_m), dtype=float)
    if (controls.ndim not in (3, 4) or controls.shape[0] != 2 or lengths.shape != (controls.ndim - 1,)
            or not np.all(np.isfinite(lengths) & (lengths > 0))):
        raise ValueError("invalid control domain")
    gradient = np.zeros_like(controls)
    value = 0.0
    for name, row, g in zip(("max_grad_L", "max_grad_t"), controls, gradient, strict=True):
        if name not in limits:
            continue
        for axis, length in enumerate(lengths):
            if row.shape[axis] == 1:
                continue
            scale = (row.shape[axis] - 1) / (1000 * length * limits[name])
            diff = np.diff(row, axis=axis) * scale
            value += np.mean(diff**2)
            delta = (2 * scale / diff.size) * np.moveaxis(diff, axis, 0)
            target = np.moveaxis(g, axis, 0)
            target[1:] += delta
            target[:-1] -= delta
    return float(value), gradient


def _measure(x, spec, domain_m, smoothness):
    settings = normalize_smoothness(smoothness)
    edges = control_edges(spec, domain_m, settings)
    lo, hi = bounds(spec)
    x = np.asarray(reject_boolean(x), dtype=float)
    if x.shape != lo.shape or not np.isfinite(x).all() or np.any((x < lo) | (x > hi)):
        raise ValueError("invalid continuous decision")
    field = from_decision_vector(
        x, "Gyroid", 1.0, *domain_m[:2], **spec, Lz_domain=domain_m[2] if "n_ctrl_z" in spec else None
    )
    report = {}
    for f in ("L", "t"):
        if "max_grad_" + f not in settings:
            continue
        g = settings["max_grad_" + f]
        slope = max((abs(float(x[e.j] - x[e.i])) / e.distance_mm for e in edges if e.field == f), default=0.0)
        upper, span = gradient_certificate(field, f)
        report[f] = dict(
            max_edge_slope=slope,
            grad_upper=upper,
            worst_span=span,
            limit=g,
            reduction_factor=1.0,
            feasible=bool(max(slope, upper) <= g * (1 + 1e-10) + 1e-12),
        )
    return x, report


def validate_decision(x, spec, domain_m, smoothness):
    """Check an actual proposal, including an archived one. Never repair it."""
    _, report = _measure(x, spec, domain_m, smoothness)
    if not all(r["feasible"] for r in report.values()):
        raise ValueError("smoothness_infeasible")
    return report


def make_feasible(x, spec, domain_m, smoothness):
    vector, before = _measure(x, spec, domain_m, smoothness)
    result = vector.copy()
    for f, values in zip(("L", "t"), np.split(result, 2)):
        if f not in before or before[f]["feasible"]:
            continue
        row = before[f]
        alpha = math.nextafter(row["limit"] / max(row["max_edge_slope"], row["grad_upper"]), 0.0)
        mean = float(np.clip(values.mean(), values.min(), values.max()))
        values[:] = mean + alpha * (values - mean)
        row["reduction_factor"] = alpha
    report = validate_decision(result, spec, domain_m, smoothness)
    for f, row in report.items():
        row["reduction_factor"] = before[f]["reduction_factor"]
    return result, report


def feasible_batch(blocks, count, spec, domain_m, smoothness, history=(), *, atol=1e-12):
    """Consume at most eight consecutive proposal blocks. Preserve their order."""
    from itertools import islice

    seen = list(history)
    accepted = []
    for block in islice(blocks, 8):
        for proposal in block:
            x, report = make_feasible(proposal, spec, domain_m, smoothness)
            if any(np.allclose(x, old, rtol=0.0, atol=atol) for old in seen):
                continue
            seen.append(x)
            accepted.append((x, report))
            if len(accepted) == count:
                return accepted
    raise ValueError("proposal_exhausted")


def select_restart(active_batches, spec, domain_m, smoothness, score_batches, *, history=(), atol=1e-12):
    """Repair each whole q-batch and rank the repaired active coordinates together."""
    lo, hi = bounds(spec)
    active = hi > lo
    batches = np.asarray(reject_boolean(active_batches), dtype=float)
    if (
        batches.ndim != 3
        or min(batches.shape) < 1
        or batches.shape[2] != active.sum()
        or not np.all(np.isfinite(batches) & (batches >= 0) & (batches <= 1))
    ):
        raise ValueError("invalid normalized restarts")
    candidates, diagnostics = [], []
    for batch in batches:
        full = np.tile(lo, (len(batch), 1))
        full[:, active] += batch * (hi - lo)[active]
        fixed, reports = [], []
        for row in full:
            x, report = make_feasible(row, spec, domain_m, smoothness)
            if any(np.allclose(x, v, atol=atol, rtol=0) for v in (*history, *fixed)):
                break
            fixed.append(x)
            reports.append(report)
        if len(fixed) == len(batch):
            candidates.append(fixed)
            diagnostics.append(reports)
    if not candidates:
        raise ValueError("proposal_exhausted")
    normalized = (np.asarray(candidates)[:, :, active] - lo[active]) / (hi - lo)[active]
    scores = np.asarray(score_batches(normalized), dtype=float)
    if scores.shape != (len(candidates),) or not np.isfinite(scores).all():
        raise ValueError("invalid repaired acquisition scores")
    winner = int(scores.argmax())
    return np.array(candidates[winner]), diagnostics[winner]


def validate_saved_search(original, frozen, report, domain_m, *, seeded=None):
    """Check the enabled policy in both directions. Keep old records unchanged."""
    docs = (original, frozen, report)
    enabled = "smoothness" in original
    if any(("smoothness" in d) != enabled for d in docs) or any(
        ("proposal_policy" in d) != enabled for d in (frozen, report)
    ):
        raise ValueError("saved smoothness setting differs")
    if not enabled:
        return
    limits = normalize_smoothness(original["smoothness"])
    spec = frozen["field_spec"]
    if (
        any(
            normalize_smoothness(d["smoothness"]) != limits or d["proposal_policy"] != POLICY
            for d in (frozen, report)
        )
        or report["field_spec"] != spec
        or original["field_spec"] != spec
    ):
        raise ValueError("saved smoothness setting differs")
    decisions = list(report["initial_designs"])
    for batch in report["proposals"]:
        if len(batch["x_decisions"]) != frozen["q_batch"]:
            raise ValueError("saved proposal shape differs")
        decisions.extend(batch["x_decisions"])
    if seeded is not None:
        n = len(decisions) if frozen["method"] == "sobol" else frozen["n_init"]
        if not np.array_equal(seeded[:n], decisions[:n]):
            raise ValueError("seeded designs differ")
    for x in decisions:
        validate_decision(x, spec, domain_m, limits)
    for i, row in enumerate(report["history"]):
        if i >= len(decisions) or row["index"] != i or not np.array_equal(row["x_decision"], decisions[i]):
            raise ValueError("saved decision differs")
        validate_decision(row["x_decision"], spec, domain_m, limits)
