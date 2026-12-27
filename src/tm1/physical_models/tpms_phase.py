"""Unwrapped Neumann phases in mm and rad. Load SciPy only for a numerical request."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from itertools import product
import math

import numpy as np

from tm1.data_types.numeric_inputs import reject_boolean
from tm1.physical_models._native_gateway import TOPOLOGIES, _native_geometry

MAX_POINTS = 1_000_000
RULE = "normal_offset_v2"
PHASE_RULE = "neumann_dct1_hermite_v2"
TAU = math.tau


def cancel_flag():
    return _native_geometry.phase_module().PhaseCancel(False)


def grid_axes(domain_mm, counts, limit=MAX_POINTS):
    domain = np.asarray(reject_boolean(domain_mm), dtype=float)
    if (
        domain.shape != (3,)
        or not np.isfinite(domain).all()
        or np.any(domain <= 0)
        or len(counts) != 3
        or any(
            isinstance(n, (bool, np.bool_)) or not isinstance(n, (int, np.integer)) or n < 2 for n in counts
        )
        or math.prod(map(int, counts)) > limit
    ):
        raise ValueError("invalid or excessive three-dimensional phase grid")
    return tuple(np.linspace(0.0, d, n) for d, n in zip(domain, counts))


def point_blocks(axes, block=65536):
    shape = tuple(map(len, axes))
    for start in range(0, math.prod(shape), block):
        end = min(start + block, math.prod(shape))
        indices = np.unravel_index(np.arange(start, end), shape)
        yield slice(start, end), np.stack([x[i] for x, i in zip(axes, indices)], axis=1)


def _varying(values):
    return [d for d in range(values.ndim) if np.any(np.diff(values, axis=d))]


def _valid(cell, wall):
    if not (
        np.all(np.isfinite(cell))
        and np.all(np.isfinite(wall))
        and np.all(wall > 0)
        and np.all(cell > 2 * wall)
    ):
        raise ValueError("the complete source must satisfy L > 2*t > 0")


def _edge_average(left, right):
    r = (right - left) / left
    factor = np.ones_like(r)
    np.divide(np.log1p(r), r, out=factor, where=r != 0)
    return (TAU / left) * factor


def _prefix(pieces):
    result = [0.0]
    total = correction = 0.0
    for term in pieces:
        y = float(term) - correction
        new = total + y
        correction = (new - total) - y
        total = new
        result.append(total)
    return np.asarray(result)


def _integrate_axis(field, dim, axis):
    """Integrate the clipped source. Split each span at the two clip levels."""
    from scipy.integrate import quad
    from scipy.interpolate import PPoly

    knots, coeff = field.spline_coefficients("L")
    line = np.moveaxis(coeff, dim, 0).reshape(coeff.shape[dim], -1)[:, 0]
    degree = min(field.spline_order, line.size - 1)
    poly = PPoly.from_spline((knots[dim] * 1000, line, degree), extrapolate=False)
    lo, hi = field.L_bounds
    cuts = np.unique(np.concatenate([axis, poly.x, poly.solve(lo), poly.solve(hi)]))
    cuts = cuts[np.isfinite(cuts) & (cuts >= 0.0) & (cuts <= axis[-1])]

    def length(x):
        return min(hi, max(lo, float(poly(x))))

    def segment(x, y):
        if degree == 1:
            return (y - x) * _edge_average(length(x), length(y))
        return quad(lambda u: TAU / length(u), x, y, epsabs=1e-14, epsrel=2e-14)[0]

    prefix = _prefix(segment(x, y) for x, y in zip(cuts, cuts[1:]))
    return prefix[np.searchsorted(cuts, axis)]


def _view(v, dim):
    return v.reshape(tuple(-1 if b == dim else 1 for b in range(3)))


def _divergence(g, h):
    result = np.empty((len(g) + 1, *g.shape[1:]))
    result[0] = -2 * g[0] / h
    result[-1] = 2 * g[-1] / h
    result[1:-1] = (g[:-1] - g[1:]) / h
    return result


def _check_mode(rhs):
    weighted = rhs.copy()
    for d in range(3):
        np.moveaxis(weighted, d, 0)[[0, -1]] *= 0.5
    limit = 256 * np.finfo(float).eps * float(np.abs(weighted).sum())
    total = float(weighted.sum())
    if abs(total) > limit:
        total = math.fsum(weighted.flat)
    if not math.isfinite(total) or abs(total) > limit:
        raise ValueError("inconsistent Neumann flux")
    return total


def _poisson(cell, axes, steps, k0, workers, integral):
    from scipy.fft import dctn, idctn

    options = dict(type=1, norm="backward", orthogonalize=False, workers=workers, overwrite_x=True)
    spectrum = np.zeros(cell.shape)
    for d, (axis, h) in enumerate(zip(axes, steps)):
        spectrum += _view((2 * np.sin(np.linspace(0.0, np.pi / 2, len(axis))) / h) ** 2, d)
    spectrum[0, 0, 0] = np.inf
    phase = np.empty((*cell.shape, 3))
    residuals, zero_modes = [], []
    for d, h in enumerate(steps):
        source = np.moveaxis(cell, d, 0)
        edge = _edge_average(source[:-1], source[1:]) - k0
        if d in integral:
            centered_edges = np.diff(integral[d]) / h - k0
            edge[:] = centered_edges[:, None, None]
        rhs = np.ascontiguousarray(np.moveaxis(_divergence(edge, h), 0, d))
        del edge
        zero_modes.append(_check_mode(rhs))
        if d in integral:
            # Accumulate the correction before restoring the carrier. Directly
            # subtracting two large prefixes loses the residual for small slopes.
            correction = _prefix(centered_edges * h)
            u = np.broadcast_to(_view(correction, d), cell.shape)
            phase[..., d] = u + k0 * _view(axes[d], d)
        else:
            v = dctn(rhs.copy(), **options)
            v /= spectrum
            v[0, 0, 0] = 0.0
            u = idctn(v, **options)
            del v
            u -= u[0, 0, 0]
            phase[..., d] = u + k0 * _view(axes[d], d)
        scale = np.abs(rhs).max() + 4 * sum(1 / hb**2 for hb in steps) * np.abs(u).max()
        for b, hb in enumerate(steps):
            diff = np.diff(np.moveaxis(u, b, 0), axis=0) / hb
            rhs -= np.moveaxis(_divergence(diff, hb), 0, b)
            del diff
        residual = float(np.max(np.abs(rhs)) / max(scale, 1e-30))
        if not math.isfinite(residual) or residual > 1e-11:
            raise ValueError(f"phase residual {residual} exceeds the tolerance")
        residuals.append(residual)
        del u, rhs
    return phase, tuple(residuals), tuple(zero_modes)


def _derivatives(P, cell, steps, exact):
    J = np.empty((*cell.shape, 3, 3))
    for d, h in enumerate(steps):
        p = np.moveaxis(P, d, 0)
        j = np.moveaxis(J[..., d], d, 0)
        j[1:-1] = (p[2:] - p[:-2]) / (2 * h)
        j[[0, -1]] = 0.0
        j[[0, -1], ..., d] = TAU / np.moveaxis(cell, d, 0)[[0, -1]]
        if d in exact:
            J[..., d, d] = TAU / cell
    return J


def gradient_envelope(P, J, steps, radius):
    """Bound every Hermite derivative with its degree-(2,3,3) control net.

    End layers equal the nodal derivative. The middle layer uses the edge
    secant and up to two signed transverse derivative differences.
    """
    bound = np.zeros((3, 3))
    extension = np.zeros_like(bound)
    for a in range(3):
        for b, h in enumerate(steps):
            slopes = np.moveaxis(J[..., a, b], b, 0)
            middle = 3 * np.diff(P[..., a], axis=b) / h
            middle = np.moveaxis(middle, b, 0)
            middle -= slopes[:-1]
            middle -= slopes[1:]
            np.abs(middle, out=middle)
            for c in range(3):
                if c != b:
                    diff = np.abs(np.diff(J[..., a, c], axis=b))
                    middle += np.moveaxis(diff, b, 0) * (steps[c] / h)
                    # On a clamped c-face J_ac is a product of cubic H functions.
                    extension[a, b] += 1.5 * radius * float(diff.max()) / h
            bound[a, b] = max(float(np.abs(slopes).max()), float(middle.max()))
    return float(np.linalg.norm(bound, 2)), float(np.linalg.norm(bound + extension, 2))


@dataclass(frozen=True)
class PhasePlan:
    axes: tuple
    P: np.ndarray
    J: np.ndarray
    L: np.ndarray
    t: np.ndarray
    topology: str
    delta: float
    iterations: int
    source: str
    k0: float
    constant_k: float
    constant_t: float
    t_min: float
    L_min: float
    radius: float
    eps_g: float
    g_max: float
    ell_min: float
    residuals: tuple
    zero_modes: tuple
    integral_axes: tuple
    workers: int
    phase_plan_sha256: str

    @property
    def domain_mm(self):
        return tuple(float(x[-1]) for x in self.axes)

    @property
    def steps(self):
        return tuple(float(x[1]) for x in self.axes)

    @property
    def gradient_residual(self):
        worst = 0.0
        for b in range(3):
            diff = self.J[..., b, :].copy()
            diff[..., b] -= TAU / self.L
            worst = max(worst, float(np.linalg.norm(diff, axis=-1).max()))
        return worst

    def sample(self, xyz, *, walls=True, cancel=None):
        points = np.asarray(reject_boolean(xyz), dtype=float)
        if points.ndim != 2 or points.shape[1] != 3 or not np.isfinite(points).all():
            raise ValueError("expected finite xyz rows in mm")
        values = _native_geometry.phase_sample(self, points, 28 if walls else 18, self.workers, cancel)
        result = dict(
            P=values[:, :3],
            J=values[:, 3:12].reshape(-1, 3, 3),
            L=values[:, 12],
            t=values[:, 13],
            q=values[:, 14],
            g=values[:, 15:18],
        )
        if walls:
            result.update(
                d=values[:, 18],
                T=values[:, 19],
                f_lo=values[:, 20],
                f_hi=values[:, 21],
                F=np.abs(values[:, 18]) - 0.5 * values[:, 19],
                foot=values[:, 22:25],
                residual=values[:, 25],
                tangent=values[:, 26],
                resolved=values[:, 27].astype(bool),
            )
        return result

    def classify(self, xyz, cancel=None):
        return _native_geometry.phase_sample(self, xyz, 4, self.workers, cancel)


def _digest(arrays, data):
    sha = hashlib.sha256(repr(data).encode("ascii"))
    for a in arrays:
        sha.update(str(a.shape).encode("ascii"))
        for start in range(0, a.size, 65536):
            piece = np.array(a.flat[start : start + 65536], dtype="<f8")
            piece[piece == 0.0] = 0.0
            sha.update(piece)
    return sha.hexdigest()


def solve_phase(
    domain_mm,
    L_mm,
    t_mm,
    *,
    topology="Gyroid",
    counts=None,
    delta=0.0,
    iterations=12,
    workers=1,
    source="nodal",
    _dependence=None,
    _integral=None,
    _lower_bounds=None,
):
    """Use scalar or boundary-node inputs in xyz order. Keep all phases unwrapped."""
    delta = float(reject_boolean(delta))
    if (
        topology not in TOPOLOGIES
        or not math.isfinite(delta)
        or iterations not in (4, 8, 12)
        or type(iterations) is not int
        or type(workers) is not int
        or not 1 <= workers <= 8
    ):
        raise ValueError("invalid phase settings")
    inputs = tuple(np.asarray(reject_boolean(a), dtype=float) for a in (L_mm, t_mm))
    if counts is None:
        counts = next((v.shape for v in inputs if v.ndim), (2, 2, 2))
    axes = grid_axes(domain_mm, counts)
    shape = tuple(map(len, axes))
    if any(a.ndim and a.shape != shape for a in inputs):
        raise ValueError("phase node fields must match the grid")
    cell, wall = (np.array(np.broadcast_to(a, shape), order="C", copy=True) for a in inputs)
    _valid(cell, wall)
    varying = _varying(cell) if _dependence is None else _dependence
    steps = tuple(float(a[1]) for a in axes)
    k0 = TAU / float(cell.mean())
    integral = {} if _integral is None else _integral
    if not varying:
        k0 = TAU / float(cell.flat[0])
        P, J = np.empty((*shape, 3)), np.zeros((*shape, 3, 3))
        for a in range(3):
            P[..., a] = k0 * _view(axes[a], a)
            J[..., a, a] = k0
        residuals = zero_modes = (0.0,) * 3
        sigma = extended = k0
    else:
        if min(shape) < 3:
            raise ValueError("refine all axes for a coupled phase solve")
        if len(varying) == 1 and not integral:
            d = varying[0]
            line = np.moveaxis(cell, d, 0)[:, 0, 0]
            integral[d] = _prefix(steps[d] * _edge_average(line[:-1], line[1:]))
        P, residuals, zero_modes = _poisson(cell, axes, steps, k0, workers, integral)
        J = _derivatives(P, cell, steps, integral)
        sigma, extended = gradient_envelope(P, J, steps, float(wall.max()))
    if not np.isfinite(P).all() or not np.isfinite(J).all() or P[0, 0, 0].any():
        raise ValueError("invalid phase or anchor")
    # Gyroid: |p|² + phi² = 3 - sum(s²) + sum(s_i²*s_j²) <= 3.
    # Diamond: |p|² + 3*phi² = 3 + sum(sin(2P_i)*sin(2P_j)) <= 6.
    g_max = math.sqrt(3 if topology == "Gyroid" else 6) * extended * (1 + 1e-12)
    L_min, t_min = float(cell.min()), float(wall.min())
    if _lower_bounds:
        L_min, t_min = min(L_min, _lower_bounds[0]), min(t_min, _lower_bounds[1])
    arrays = (*axes, P, J, cell, wall)
    for a in arrays:
        a.flags.writeable = False
    sha = _digest(arrays, (PHASE_RULE, RULE, topology, delta, iterations, L_min, t_min, source))
    if (
        not math.isfinite(g_max)
        or not g_max > 0.0
        or any(math.ulp(float(a[-1])) > 0.001 * t_min for a in axes)
    ):
        raise ValueError("phase or coordinate precision is insufficient")
    return PhasePlan(
        axes,
        P,
        J,
        cell,
        wall,
        topology,
        delta,
        iterations,
        source,
        k0,
        0.0 if varying else k0,
        float(wall.flat[0]) if not np.ptp(wall) else 0.0,
        t_min,
        L_min,
        float(wall.max()),
        1e-8 * TAU / float(cell.max()),
        g_max,
        TAU / sigma,
        residuals,
        zero_modes,
        tuple(integral),
        workers,
        sha,
    )


def from_control_field(field, counts=None, *, depth_mm=None, delta=0.0, **options):
    from tm1.physical_models.continuous_field import bernstein_pieces

    from numbers import Real
    if isinstance(delta, bool) or not isinstance(delta, Real) or not math.isfinite(delta):
        raise ValueError("continuous fields require a finite scalar delta")
    if (field.Lz_domain is None) == (depth_mm is None):
        raise ValueError("supply exactly one depth")
    D = (
        field.L_domain * 1000,
        field.H_domain * 1000,
        field.Lz_domain * 1000 if depth_mm is None else depth_mm,
    )
    _valid(field.L_ctrl, field.t_ctrl)
    varying = _varying(field.L_ctrl)
    if counts is None:
        sizes = (*field.L_ctrl.shape, 1)[:3]
        counts = (
            tuple(max(8, 8 * (n - 1)) + 1 for n in sizes) if varying or _varying(field.t_ctrl) else (2,) * 3
        )
    axes = grid_axes(D, counts)
    coordinates = [a / 1000 for a in axes]
    for a, length in zip(coordinates, (field.L_domain, field.H_domain, field.Lz_domain)):
        if length is not None:
            a[-1] = length
    cell, wall = field.evaluate_box(*coordinates)
    lower = []
    for name, ctrl, bounds in (("L", field.L_ctrl, field.L_bounds), ("t", field.t_ctrl, field.t_bounds)):
        minimum = ctrl.flat[0] if not np.ptp(ctrl) else bernstein_pieces(field, name)[1].min()
        lower.append(float(np.clip(minimum, *bounds)))
    integral = {}
    if len(varying) == 1:
        d = varying[0]
        integral[d] = _integrate_axis(field, d, axes[d])
    return solve_phase(
        D,
        cell,
        wall,
        topology=field.tpms_type,
        source="control_field",
        delta=delta,
        _dependence=varying,
        _integral=integral,
        _lower_bounds=lower,
        **options,
    )


def from_cell_fields(domain_mm, centers_mm, L_mm, t_mm, *, counts=None, **options):
    """Reconstruct a verified cell archive. Clamp only outside the outer centers."""
    domain = tuple(reject_boolean(domain_mm))
    if centers_mm is None or len(centers_mm) != 3 or len(domain) != 3:
        raise ValueError("three physical center axes are required")
    centers = tuple(np.asarray(reject_boolean(v), dtype=float) for v in centers_mm)
    for c, D in zip(centers, domain):
        if (
            c.ndim != 1
            or not c.size
            or not np.isfinite(c).all()
            or c[0] <= 0
            or c[-1] >= D
            or np.any(np.diff(c) <= 0)
        ):
            raise ValueError("cell centers must increase strictly inside the box")
    fields = tuple(np.asarray(reject_boolean(x), dtype=float) for x in (L_mm, t_mm))
    shape = tuple(map(len, centers))
    if any(v.ndim and v.shape != shape for v in fields):
        raise ValueError("field and cell centers disagree")
    _valid(*fields)
    if counts is None:
        counts = tuple(max(9, min(97, 4 * n + 1)) for n in shape)
    axes = grid_axes(domain, counts)
    varying = _varying(fields[0])

    def interpolate(v):
        if not v.ndim or not np.ptp(v):
            return float(v.flat[0])
        for d in sorted(range(3), key=lambda i: len(axes[i]) / len(centers[i])):
            x, c = axes[d], centers[d]
            i = np.clip(c.searchsorted(x), 0, len(c) - 1)
            j = np.maximum(i - 1, 0)
            w = _view((x.clip(c[0], c[-1]) - c[j]) / np.where(i == j, 1.0, c[i] - c[j]), d)
            v = np.take(v, j, axis=d) * (1 - w) + np.take(v, i, axis=d) * w
        return v

    integral = {}
    if len(varying) == 1:
        d = varying[0]
        cuts = np.union1d(centers[d], axes[d])
        line = np.interp(cuts, centers[d], np.moveaxis(fields[0], d, 0)[:, 0, 0])
        prefix = _prefix(np.diff(cuts) * _edge_average(line[:-1], line[1:]))
        integral[d] = prefix[np.searchsorted(cuts, axes[d])]
    return solve_phase(
        domain,
        *map(interpolate, fields),
        source="cell_reconstruction",
        _dependence=varying,
        _integral=integral,
        _lower_bounds=tuple(float(a.min()) for a in fields),
        **options,
    )


def compare_plans(plan, reference, *, cancel=None):
    """Compare anchored fields at all nodes of the finer grid, including its midpoints."""
    if plan.domain_mm != reference.domain_mm or plan.topology != reference.topology or plan.delta != reference.delta:
        raise ValueError("different phase domains")
    worst = np.zeros(4)
    for _, points in point_blocks(reference.axes, 16384):
        a, b = (p.sample(points, walls=False, cancel=cancel) for p in (plan, reference))
        error = np.linalg.norm(a["J"] - b["J"], ord=2, axis=(1, 2)) * b["L"] / TAU
        worst = np.maximum(
            worst,
            [
                np.abs(a["P"] - b["P"]).max(),
                error.max(),
                np.max(np.abs(a["L"] / b["L"] - 1)),
                np.max(np.abs(a["t"] / b["t"] - 1)),
            ],
        )
    return dict(
        max_phase_rad=float(worst[0]),
        relative_J=float(worst[1]),
        relative_L=float(worst[2]),
        relative_t=float(worst[3]),
        passed=bool(np.all(worst <= 0.01)),
    )


def _bernstein_split_matrix(degree, t, *, right=False):
    """Exact de Casteljau matrix restricting a degree-p Bernstein polynomial on [0,1] to [0,t] or [t,1]."""
    n = degree + 1
    M = np.zeros((n, n), dtype=float)
    for k in range(n):
        c = np.zeros(n, dtype=float)
        c[k] = 1.0
        for r in range(1, n):
            next_c = (1.0 - t) * c[:-1] + t * c[1:]
            if not right:
                M[r, k] = next_c[0]
            else:
                M[degree - r, k] = next_c[-1]
            c = next_c
        if not right:
            M[0, k] = 1.0 if k == 0 else 0.0
        else:
            M[degree, k] = 1.0 if k == degree else 0.0
    return M


def _restrict_bernstein_1d(C, axis, u0, u1, a, b):
    """Restrict Bernstein coefficients along `axis` from [u0, u1] to [a, b]."""
    p = C.shape[axis] - 1
    if p == 0 or (a <= u0 and b >= u1):
        return C
    span = u1 - u0
    alpha = max(0.0, min(1.0, (a - u0) / span))
    beta = max(0.0, min(1.0, (b - a) / max(u1 - a, 1e-30)))
    mat = _bernstein_split_matrix(p, beta, right=False) @ _bernstein_split_matrix(p, alpha, right=True)
    return np.moveaxis(np.tensordot(C, mat, axes=([axis], [1])), -1, axis)


def _exact_univariate_error(plan, field, name, axis, tol=0.01):
    """Compute exact global max |plan/source - 1| for a 1D varying clipped spline."""
    from scipy.interpolate import PPoly

    lo, hi = field.L_bounds if name == "L" else field.t_bounds
    knots, coeff = field.spline_coefficients(name)
    line = np.moveaxis(coeff, axis, 0).reshape(coeff.shape[axis], -1)[:, 0]
    degree = min(field.spline_order, line.size - 1)
    span = plan.domain_mm[axis]
    knots_mm = np.asarray(knots[axis], dtype=float) * 1000.0
    knots_mm[0], knots_mm[-1] = 0.0, span
    poly = PPoly.from_spline((knots_mm, line, degree), extrapolate=False)
    clip_lo = poly.solve(lo, extrapolate=False)
    clip_hi = poly.solve(hi, extrapolate=False)
    raw_cuts = np.concatenate([plan.axes[axis], poly.x, clip_lo, clip_hi])
    raw_cuts = raw_cuts[np.isfinite(raw_cuts) & (raw_cuts >= 0.0) & (raw_cuts <= span)]
    cuts = np.unique(np.concatenate([np.array([0.0, span]), raw_cuts]))
    arr = plan.L if name == "L" else plan.t
    plan_moved = np.moveaxis(arr, axis, 0)
    plan_min = plan_moved.min(axis=(1, 2))
    plan_max = plan_moved.max(axis=(1, 2))
    # Verify non-varying transverse axes have matching min/max slices.
    slices = (plan_min,) if np.array_equal(plan_min, plan_max) else (plan_min, plan_max)
    p_axis = plan.axes[axis]
    d1 = poly.derivative(1) if degree >= 1 else None
    d2 = poly.derivative(2) if degree >= 2 else None
    d3 = poly.derivative(3) if degree >= 3 else None

    def eval_f(x):
        return min(hi, max(lo, float(poly(x))))

    worst = 0.0
    for p1d in slices:
        g_cuts = np.interp(cuts, p_axis, p1d)
        for i in range(len(cuts) - 1):
            a, b = float(cuts[i]), float(cuts[i + 1])
            h = b - a
            if h <= 0.0:
                continue
            g0, g1 = float(g_cuts[i]), float(g_cuts[i + 1])
            worst = max(worst, abs(g0 / eval_f(a) - 1.0), abs(g1 / eval_f(b) - 1.0))
            mid = 0.5 * (a + b)
            s_mid = float(poly(mid))
            g_mid = 0.5 * (g0 + g1)
            worst = max(worst, abs(g_mid / min(hi, max(lo, s_mid)) - 1.0))
            if degree >= 2 and lo < s_mid < hi:
                m = (g1 - g0) / h
                c0 = float(poly(a))
                c1 = float(d1(a))
                c2 = 0.5 * float(d2(a))
                c3 = (float(d3(a)) / 6.0) if d3 is not None else 0.0
                # Solve d/du [(g0 + m*u) / p(a + u)] = 0 on (0, h).
                q_poly = np.array([-2.0 * m * c3, -m * c2 - 3.0 * g0 * c3, -2.0 * g0 * c2, m * c0 - g0 * c1])
                nz = np.flatnonzero(np.abs(q_poly) > 1e-30)
                if nz.size and nz[0] < 3:
                    roots = np.roots(q_poly[nz[0] :])
                    for r in roots:
                        if abs(r.imag) <= 1e-10 and 0.0 < r.real < h:
                            u = float(r.real)
                            x = a + u
                            worst = max(worst, abs((g0 + m * u) / eval_f(x) - 1.0))
    return float(worst), bool(worst <= tol)


def _certified_multiaxis_error(plan, field, name, active_axes, tol=0.01):
    """Certify |plan/source - 1| <= tol on all multi-axis spline/grid sub-boxes via Bernstein branch-and-bound."""
    from tm1.physical_models.continuous_field import bernstein_pieces

    lo, hi = field.L_bounds if name == "L" else field.t_bounds
    breaks_all, coeff_all = bernstein_pieces(field, name)
    ndim_f = len(breaks_all)
    arr = plan.L if name == "L" else plan.t
    # Slice inactive axes cleanly; reject if plan varies along an inactive axis.
    for d in range(3):
        if d not in active_axes and np.ptp(arr, axis=d).max() > 0.0:
            return math.inf, False
    # Build exact 3D-aligned active axis slices (ndim_act = len(active_axes) in {2, 3}).
    k = len(active_axes)
    # Reduce field Bernstein tensor along any field axis not in active_axes (constant degree-0 axes).
    coeff = coeff_all
    keep_f = [d for d in active_axes if d < ndim_f]
    # Keep only active field axes (inactive field axes have degree 0 / constant value).
    drop_f = [d for d in range(ndim_f) if d not in keep_f]
    for d in sorted(drop_f, reverse=True):
        coeff = np.take(coeff, 0, axis=ndim_f + d)
        coeff = np.take(coeff, 0, axis=d)
    # Now coeff has shape (ns_0, ..., ns_{k-1}, p_0+1, ..., p_{k-1}+1).
    degrees = tuple(coeff.shape[k + i] - 1 for i in range(k))
    # Build merged strictly-increasing breakpoints per active axis (in mm, from field breaks and plan axes).
    merged = []
    field_breaks = []
    for idx, d in enumerate(active_axes):
        fb = np.asarray(breaks_all[d], dtype=float).copy()
        fb[0], fb[-1] = 0.0, plan.domain_mm[d]
        field_breaks.append(fb)
        raw = np.concatenate([fb, plan.axes[d]])
        raw = raw[np.isfinite(raw) & (raw >= 0.0) & (raw <= plan.domain_mm[d])]
        u = np.unique(raw)
        # Drop sub-ulp duplicates so every sub-box has strictly positive width.
        keep = [0]
        for j in range(1, len(u)):
            if u[j] - u[keep[-1]] > 1e-12 * max(1.0, plan.domain_mm[d]):
                keep.append(j)
        if keep[-1] != len(u) - 1:
            keep[-1] = len(u) - 1
        merged.append(u[keep])

    # Extract plan array sliced to active_axes only.
    idx_slice = [slice(None) if d in active_axes else 0 for d in range(3)]
    plan_sub = np.asarray(arr[tuple(idx_slice)], dtype=float)
    plan_axes_sub = [plan.axes[d] for d in active_axes]

    def interp_plan_grid(coords_per_axis):
        """Evaluate multilinear plan_sub on tensor product of 1D coordinate arrays."""
        val = plan_sub
        for ax, (x_q, x_p) in enumerate(zip(coords_per_axis, plan_axes_sub)):
            j = np.clip(np.searchsorted(x_p, x_q, side="right") - 1, 0, len(x_p) - 2)
            w = (x_q - x_p[j]) / (x_p[j + 1] - x_p[j])
            w_view = w.reshape(tuple(-1 if m == ax else 1 for m in range(k)))
            val = np.take(val, j, axis=ax) * (1.0 - w_view) + np.take(val, j + 1, axis=ax) * w_view
        return val

    # Build initial list of (C_box, G_box) on every merged cell.
    n_cells = [len(m) - 1 for m in merged]
    C_list, G_list = [], []
    # Map each merged cell index to its parent spline span index.
    span_idx = [np.clip(np.searchsorted(fb, 0.5 * (m[:-1] + m[1:]), side="right") - 1, 0, len(fb) - 2) for fb, m in zip(field_breaks, merged)]
    for cell in product(*(range(n) for n in n_cells)):
        c_piece = coeff[tuple(span_idx[i][cell[i]] for i in range(k))]
        coords = []
        for i in range(k):
            a, b = float(merged[i][cell[i]]), float(merged[i][cell[i] + 1])
            s_i = span_idx[i][cell[i]]
            u0, u1 = float(field_breaks[i][s_i]), float(field_breaks[i][s_i + 1])
            c_piece = _restrict_bernstein_1d(c_piece, i, u0, u1, a, b)
            p = degrees[i]
            coords.append(np.array([a]) if p == 0 else np.linspace(a, b, p + 1))
        g_piece = interp_plan_grid(coords)
        C_list.append(c_piece)
        G_list.append(g_piece)

    C = np.stack(C_list, axis=0)
    G = np.stack(G_list, axis=0)
    loc = tuple(range(1, k + 1))
    # Precompute midpoint evaluation weights and half-split matrices per axis.
    mid_w = []
    left_m = []
    right_m = []
    for p in degrees:
        w = np.array([math.comb(p, r) * (0.5**p) for r in range(p + 1)], dtype=float)
        mid_w.append(w)
        left_m.append(_bernstein_split_matrix(p, 0.5, right=False))
        right_m.append(_bernstein_split_matrix(p, 0.5, right=True))

    observed = 0.0
    max_boxes = 65_536
    corner_slices = tuple(slice(None, None, max(1, p)) for p in degrees)
    for depth in range(14):
        # 1) Exact corner samples (corner Bernstein coeffs == exact values) + exact center sample.
        c_corners = C[(slice(None), *corner_slices)]
        g_corners = G[(slice(None), *corner_slices)]
        err_c = float(np.max(np.abs(g_corners / np.clip(c_corners, lo, hi) - 1.0)))
        c_mid, g_mid = C, G
        for i in range(k):
            c_mid = np.tensordot(c_mid, mid_w[i], axes=([1], [0]))
            g_mid = np.tensordot(g_mid, mid_w[i], axes=([1], [0]))
        err_m = float(np.max(np.abs(g_mid / np.clip(c_mid, lo, hi) - 1.0)))
        observed = max(observed, err_c, err_m)
        if observed > tol:
            return float(observed), False

        # 2) Certified pruning via exact Bernstein convex-hull enclosures.
        s_min = C.min(axis=loc)
        s_max = C.max(axis=loc)
        g_min = G.min(axis=loc)
        g_max = G.max(axis=loc)
        unclipped_safe = (
            (s_min >= lo)
            & (s_max <= hi)
            & ((G - (1.0 + tol) * C).max(axis=loc) <= 0.0)
            & (((1.0 - tol) * C - G).max(axis=loc) <= 0.0)
        )
        low_safe = (s_max <= lo) & (np.maximum(np.abs(g_min / lo - 1.0), np.abs(g_max / lo - 1.0)) <= tol)
        high_safe = (s_min >= hi) & (np.maximum(np.abs(g_min / hi - 1.0), np.abs(g_max / hi - 1.0)) <= tol)
        f_lo = np.clip(s_min, lo, hi)
        f_hi = np.clip(s_max, lo, hi)
        box_safe = np.maximum(np.abs(g_max / f_lo - 1.0), np.abs(g_min / f_hi - 1.0)) <= tol
        undecided = ~(unclipped_safe | low_safe | high_safe | box_safe)
        if not np.any(undecided):
            return float(observed), True
        C = C[undecided]
        G = G[undecided]
        if len(C) * 2 > max_boxes:
            return float(max(observed, tol + 1e-12)), False
        # 3) Split remaining undecided boxes in half along round-robin active axis.
        split_ax = depth % k
        ax_dim = split_ax + 1
        LM, RM = left_m[split_ax], right_m[split_ax]
        C_l = np.moveaxis(np.tensordot(C, LM, axes=([ax_dim], [1])), -1, ax_dim)
        C_r = np.moveaxis(np.tensordot(C, RM, axes=([ax_dim], [1])), -1, ax_dim)
        G_l = np.moveaxis(np.tensordot(G, LM, axes=([ax_dim], [1])), -1, ax_dim)
        G_r = np.moveaxis(np.tensordot(G, RM, axes=([ax_dim], [1])), -1, ax_dim)
        C = np.concatenate([C_l, C_r], axis=0)
        G = np.concatenate([G_l, G_r], axis=0)
    return float(max(observed, tol + 1e-12)), False


def _field_scalar_fidelity(plan, field, name, tol=0.01):
    ctrl = field.L_ctrl if name == "L" else field.t_ctrl
    lo, hi = field.L_bounds if name == "L" else field.t_bounds
    arr = plan.L if name == "L" else plan.t
    active = _varying(ctrl)
    if not active:
        exact = float(np.clip(ctrl.flat[0], lo, hi))
        err = float(np.max(np.abs(arr / exact - 1.0)))
        return err, bool(err <= tol), []
    if len(active) == 1:
        err, ok = _exact_univariate_error(plan, field, name, active[0], tol=tol)
        return err, ok, ([] if ok else ["xyz"[active[0]]])
    err, ok = _certified_multiaxis_error(plan, field, name, active, tol=tol)
    return err, ok, ([] if ok else ["xyz"[d] for d in active])


def _source_fidelity(plan, field, *, cancel=None):
    """Verify plan.L and plan.t directly against the clipped continuous control field without blind spots."""
    if cancel is not None and cancel.cancelled():
        raise RuntimeError("phase sampling cancelled")
    err_L, ok_L, axes_L = _field_scalar_fidelity(plan, field, "L", tol=0.01)
    if cancel is not None and cancel.cancelled():
        raise RuntimeError("phase sampling cancelled")
    err_t, ok_t, axes_t = _field_scalar_fidelity(plan, field, "t", tol=0.01)
    ctrl_dims = (len(field.ctrl_x), len(field.ctrl_y), 1 if field.ctrl_z is None else len(field.ctrl_z))
    varying_axes = set(_varying(field.L_ctrl)) | set(_varying(field.t_ctrl))
    refine_axes = list(dict.fromkeys([*axes_L, *axes_t]))
    for d in sorted(varying_axes):
        if (not ok_L or not ok_t) and plan.L.shape[d] < ctrl_dims[d] and "xyz"[d] not in refine_axes:
            refine_axes.append("xyz"[d])
    return dict(
        source_relative_L=float(err_L),
        source_relative_t=float(err_t),
        refine_axes=refine_axes,
        passed=bool(ok_L and ok_t),
    )


def check_refinement(plan, field, *, cancel=None):
    if not np.ptp(field.L_ctrl) and not np.ptp(field.t_ctrl):
        return dict(
            direction="analytic",
            max_phase_rad=0.0,
            relative_J=0.0,
            relative_L=0.0,
            relative_t=0.0,
            source_relative_L=0.0,
            source_relative_t=0.0,
            refine_axes=[],
            passed=True,
        )
    source = _source_fidelity(plan, field, cancel=cancel)
    shape = plan.L.shape
    ctrl_sizes = (len(field.ctrl_x), len(field.ctrl_y), 1 if field.ctrl_z is None else len(field.ctrl_z))
    varying_any = set(_varying(field.L_ctrl)) | set(_varying(field.t_ctrl))
    varies_L = bool(np.ptp(field.L_ctrl))
    refined = tuple(
        max(2 * n - 1, ctrl_sizes[d] if d in varying_any else 2, 3 if varies_L else 2)
        for d, n in enumerate(shape)
    )
    reverse = math.prod(refined) > MAX_POINTS
    if reverse:
        refined = tuple((n + 1) // 2 for n in shape)
    if min(refined) < 2 or (varies_L and min(refined) < 3):
        return dict(
            direction="unresolved",
            source_relative_L=source["source_relative_L"],
            source_relative_t=source["source_relative_t"],
            refine_axes=source["refine_axes"],
            passed=False,
        )
    other = from_control_field(
        field,
        refined,
        depth_mm=plan.domain_mm[2] if field.ctrl_z is None else None,
        workers=plan.workers,
        iterations=plan.iterations,
        delta=plan.delta,
    )
    error = (
        compare_plans(other, plan, cancel=cancel) if reverse else compare_plans(plan, other, cancel=cancel)
    )
    passed = bool(error["passed"] and source["passed"])
    refine_axes = list(source["refine_axes"])
    if not passed and not refine_axes:
        refine_axes = ["xyz"[d] for d in sorted(varying_any)]
    return {
        "direction": "coarser" if reverse else "finer",
        "reference_counts": list(refined),
        **error,
        "source_relative_L": source["source_relative_L"],
        "source_relative_t": source["source_relative_t"],
        "refine_axes": refine_axes,
        "passed": passed,
    }


def sample_phase_walls(plan, axes_mm, rule=RULE, *, cancel=None):
    if rule != RULE or len(axes_mm) != 3:
        raise ValueError("expected a 3D normal_offset_v2 query")
    axes = tuple(np.asarray(reject_boolean(x), dtype=float) for x in axes_mm)
    shape = tuple(map(len, axes))
    if math.prod(shape) > 4_000_000:
        raise ValueError("excessive phase sampling grid")
    for a, span in zip(axes, plan.domain_mm):
        if (
            a.ndim != 1
            or not a.size
            or not np.isfinite(a).all()
            or np.any(np.diff(a) <= 0)
            or a[0] < 0
            or a[-1] > span
        ):
            raise ValueError("invalid sample axes")
    out = {key: np.empty(shape) for key in ("q", "f_lo", "f_hi", "F")}
    for block, points in point_blocks(axes):
        values = plan.sample(points, cancel=cancel)
        if not values["resolved"].all():
            raise ValueError("unresolved normal offset at the sampled wall")
        for key, arr in out.items():
            arr.reshape(-1)[block] = values[key]
    return out
