"""Tangent balls on the extended Hermite grid of the ideal normal offset."""

from __future__ import annotations

import math
import time

import numpy as np


def _check(cancel, deadline):
    if cancel is not None and cancel.cancelled():
        raise RuntimeError("QC cancelled")
    if time.monotonic() > deadline:
        raise ValueError("qc_timeout")


def _up(x):
    return np.nextafter(x, np.inf)


def _down(x):
    return np.nextafter(x, -np.inf)


def _norm_upper(v):
    total = 0.0
    for entry in v:
        total = _up(total + _up(entry * entry))
    return _up(np.sqrt(total))


def _divide(lo, hi, left, right):
    """Divide a signed interval by a positive interval."""
    return _down(lo / np.where(lo < 0, left, right)), _up(
        hi / np.where(hi > 0, left, right)
    )


def _net(plan, cells):
    """Enclose the 64 Bernstein coefficients. Outer spans have degree one."""
    n = np.array(plan.L.shape) - 1
    h = np.array(plan.domain_mm) / n
    R = plan.radius
    outer = (cells < 0) | (cells == n)
    widths = np.where(outer, R, h)
    lower = np.where(outer, R, _down(widths))
    upper = np.where(outer, R, _up(widths))
    if np.any(lower <= 0):
        raise ValueError("invalid_tube_grid")
    nodes, weights = [], []
    r = np.arange(4)
    for i in range(3):
        c = cells[:, i, None]
        dims = [-1, 1, 1, 1]
        dims[i + 1] = 4
        nodes.append(np.clip(c + r // 2, 0, n[i]).reshape(dims))
        factors = np.where(c < 0, r - 3, np.where(c == n[i], r, [0, 1, -1, 0]))
        a = _down(lower[:, i, None] / 3)
        b = _up(upper[:, i, None] / 3)
        weights.append(
            (
                _down(np.where(factors < 0, b, a) * factors).reshape(*dims, 1),
                _up(np.where(factors < 0, a, b) * factors).reshape(*dims, 1),
            )
        )
    at = tuple(nodes)
    lo = hi = plan.P[at]
    for i, (a, b) in enumerate(weights):
        j = plan.J[(*at, slice(None), i)]
        left, right = j * a, j * b
        lo = _down(lo + _down(np.minimum(left, right)))
        hi = _up(hi + _up(np.maximum(left, right)))
    corners = tuple(v[:, ::3, ::3, ::3] for v in nodes)
    half = _up(plan.t[corners].max(axis=(1, 2, 3)) * 0.5)
    return lo, hi, lower, upper, half


def _diff(lo, hi, left, right, axis, degree):
    a = (slice(None),) * (axis + 1)
    b, c = a + (slice(1, None),), a + (slice(None, -1),)
    return _divide(
        _down(degree * _down(lo[b] - hi[c])),
        _up(degree * _up(hi[b] - lo[c])),
        left[:, axis, None, None, None, None],
        right[:, axis, None, None, None, None],
    )


def _bounds(plan, cells):
    lo, hi, left, right, half = _net(plan, cells)
    reduce = (1, 2, 3)
    jlo, jhi, maxima = [], [], []
    for i in range(3):
        a, b = _diff(lo, hi, left, right, i, 3)
        jlo.append(a.min(axis=reduce))
        jhi.append(b.max(axis=reduce))
        for j in range(i, 3):
            aa, bb = _diff(a, b, left, right, j, 2 if j == i else 3)
            m = np.maximum(-aa.min(axis=reduce), bb.max(axis=reduce))
            maxima.extend([m.T] * (1 if j == i else 2))
    # Any finite center is valid. Only the distance to it needs an enclosure.
    k = np.maximum(0, sum(jlo[d][:, d] + jhi[d][:, d] for d in range(3)) / 6)
    center = k[:, None, None] * np.eye(3)
    deviation = np.maximum(
        _up(center - np.stack(jlo, 1)), _up(np.stack(jhi, 1) - center)
    )
    e = _norm_upper(deviation.reshape(-1, 9).T)
    return (
        np.maximum(0, _down(k - e)),
        _up(k + e),
        _norm_upper(np.concatenate(maxima)),
        half,
    )


def _validate(plan):
    if (
        plan.topology not in ("Gyroid", "Diamond")
        or plan.iterations not in (4, 8, 12)
        or not math.isfinite(plan.delta)
        or not math.isfinite(plan.constant_k)
        or plan.constant_k < 0
        or len(plan.axes) != 3
        or plan.L.shape != tuple(map(len, plan.axes))
        or plan.t.shape != plan.L.shape
        or plan.P.shape != (*plan.L.shape, 3)
        or plan.J.shape != (*plan.L.shape, 3, 3)
        or any(
            not np.isfinite(v).all() or v.dtype != np.float64
            for v in (plan.P, plan.J, plan.L, plan.t)
        )
        or not 0 < plan.t_min <= plan.t.min()
        or plan.radius != plan.t.max()
        or not np.all(plan.L > 2 * plan.t)
        or (plan.constant_t and not np.all(plan.t == plan.constant_t))
    ):
        raise ValueError("invalid_tube_grid")
    for i, x in enumerate(plan.axes):
        if (
            len(x) < 2
            or not np.all(np.diff(x) > 0)
            or not np.array_equal(x, np.linspace(0, x[-1], len(x)))
        ):
            raise ValueError("invalid_tube_grid")
        if plan.constant_k and (
            not np.all(plan.J[..., i, :] == np.eye(3)[i] * plan.constant_k)
            or not np.all(np.moveaxis(plan.P[..., i], i, -1) == plan.constant_k * x)
            or not np.all(plan.L == plan.L.flat[0])
            or plan.constant_k != math.tau / float(plan.L.flat[0])
        ):
            raise ValueError("invalid_constant_phase")


def _reduce_neighbors(H, m, cancel, deadline):
    from scipy.ndimage import maximum_filter1d

    for axis, size in enumerate(m):
        _check(cancel, deadline)
        H = maximum_filter1d(
            H, 2 * min(size, H.shape[axis]) + 1, axis=axis, mode="constant", cval=0
        )
    return H


def _index(shape, flat):
    return [int(i) - 1 for i in np.unravel_index(flat, shape)]


def _tube(plan, cancel, deadline, byte_limit):
    _check(cancel, deadline)
    _validate(plan)
    shape = tuple(k + 1 for k in plan.L.shape)
    size = math.prod(shape)
    # Include interval temporaries, derivative nets and the full-grid reductions.
    batch = min(1024, (byte_limit - 96 * size) // (48 << 10))
    if batch < 1:
        raise ValueError("qc_capacity")
    diamond = plan.topology == "Diamond"
    p0 = max(
        0.0,
        _down(
            np.sqrt(
                max(
                    0,
                    _down(
                        2 - _up((3 if diamond else 1) * _up(plan.delta * plan.delta))
                    ),
                )
            )
        ),
    )
    p1 = _up(np.sqrt(6.0 if diamond else 3.0))
    G, H, a = np.empty((3, *shape))
    if plan.constant_k:
        G.fill(max(0, _down(p0 * plan.constant_k)))
        H.fill(_up(2 * _up(plan.constant_k * plan.constant_k)))
        if plan.constant_t:
            a.fill(_up(0.5 * plan.radius))
        else:
            half = _up(0.5 * plan.t)
            for d in range(3):
                _check(cancel, deadline)
                n = half.shape[d]
                i = np.arange(n + 1)
                half = np.maximum(
                    half.take(np.maximum(0, i - 1), d),
                    half.take(np.minimum(n - 1, i), d),
                )
            a[:] = half
    else:
        for start in range(0, size, batch):
            _check(cancel, deadline)
            sl = slice(start, min(size, start + batch))
            cells = (
                np.stack(np.unravel_index(np.arange(sl.start, sl.stop), shape), axis=1)
                - 1
            )
            low, high, second, half = _bounds(plan, cells)
            G.flat[sl] = np.maximum(0, _down(p0 * low))
            # Both carriers have spectral Hessian norm at most two.
            H.flat[sl] = _up(_up(2 * _up(high * high)) + _up(p1 * second))
            a.flat[sl] = half
    if not (
        np.isfinite(G).all()
        and np.isfinite(H).all()
        and np.isfinite(a).all()
        and H.min() > 0
    ):
        raise ValueError("nonfinite_tube")
    g, h = float(G.min()), float(H.max())
    global_r = max(0.0, float(_down(g / h)))
    guard = m = None
    if _down(global_r - a.max()) > 0:
        method = "global_h2"
        at = int(a.argmax())
        reach_at = int(G.argmin())
        reach = global_r
        margin = _down(reach - a.flat[at])
        nonpositive = 0
    else:
        method = "local_h2"
        width = _down(np.asarray(plan.steps))
        m = [max(1, math.ceil(x)) for x in _up(_up(1.25 * plan.radius) / width)]
        if max(m) >= 2**53:
            raise ValueError("invalid_tube_grid")
        guard = float(_down(width * m).min())
        envelope = _reduce_neighbors(H, m, cancel, deadline)
        radii = np.maximum(0, np.minimum(_down(guard / 2), _down(G / envelope)))
        margins = _down(radii - a)
        nonpositive = int(np.count_nonzero(margins <= 0))
        at, reach_at = int(margins.argmin()), int(radii.argmin())
        reach, margin = radii.flat[reach_at], margins.flat[at]
        g, h = G.flat[at], envelope.flat[at]
    _check(cancel, deadline)
    return dict(
        certified=nonpositive == 0,
        reach_lower_mm=float(reach),
        clearance_lower_mm=plan.t_min if not nonpositive else None,
        tube=dict(
            version=2,
            method=method,
            scope="ideal_normal_offset_v2",
            grid_with_extension=list(shape),
            m=m,
            guard_mm=guard,
            reach_cell_ijk=_index(shape, reach_at),
            margin_cell_ijk=_index(shape, at),
            min_margin_lower_mm=float(margin),
            half_t_upper_at_margin_mm=float(a.flat[at]),
            g_lower_at_margin=float(g),
            h_neighbor_upper_at_margin=float(h),
            global_reach_lower_mm=global_r,
            gradient_lower=float(G.min()),
            hessian_upper=float(H.max()),
            nonpositive_count=nonpositive,
            rounding="binary64_outward",
        ),
    )


def tube_bound(plan, cancel=None, deadline=math.inf, *, byte_limit=512 << 20):
    """Prove injectivity at all allowed feet, including the outer faces, edges and corners."""
    try:
        with np.errstate(over="raise", divide="raise", invalid="raise", under="ignore"):
            return _tube(plan, cancel, deadline, byte_limit)
    except (FloatingPointError, OverflowError) as exc:
        raise ValueError("nonfinite_tube") from exc
