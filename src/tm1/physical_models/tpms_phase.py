"""Unwrapped Neumann phases in mm and rad. Load SciPy only for a numerical request."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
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


def _source_check_axes(plan, field):
    """Build deterministic verification axes covering every control node, spline knot and span midpoint."""
    knots = field.spline_coefficients("L")[0]
    raw_ctrl = (field.ctrl_x * 1000.0, field.ctrl_y * 1000.0, None if field.ctrl_z is None else field.ctrl_z * 1000.0)
    varying_axes = set(_varying(field.L_ctrl)) | set(_varying(field.t_ctrl))
    order = int(field.spline_order)
    base_axes, mid_axes, fine_axes = [], [], []
    for d, span in enumerate(plan.domain_mm):
        if raw_ctrl[d] is None or d not in varying_axes:
            pts = np.array([0.0, 0.5 * span, span], dtype=float)
            base_axes.append(pts)
            mid_axes.append(pts)
            fine_axes.append(pts)
            continue
        k_pts = np.asarray(knots[d], dtype=float) * 1000.0 if d < len(knots) else np.empty(0, dtype=float)
        k_pts = k_pts[np.isfinite(k_pts) & (k_pts >= 0.0) & (k_pts <= span)]
        base = np.unique(np.concatenate([np.array([0.0, span]), raw_ctrl[d], k_pts]))
        mids = 0.5 * (base[:-1] + base[1:]) if base.size > 1 else np.empty(0, dtype=float)
        with_mid = np.unique(np.concatenate([base, mids]))
        extra = [with_mid]
        if order >= 2 and base.size > 1:
            extra.extend([0.75 * base[:-1] + 0.25 * base[1:], 0.25 * base[:-1] + 0.75 * base[1:]])
        if 1 < len(plan.axes[d]) <= 65:
            extra.append(0.5 * (plan.axes[d][:-1] + plan.axes[d][1:]))
        base_axes.append(base)
        mid_axes.append(with_mid)
        fine_axes.append(np.unique(np.concatenate(extra)))
    for candidate in (fine_axes, mid_axes, base_axes):
        if math.prod(len(a) for a in candidate) <= 262_144:
            return tuple(candidate)
    return tuple(base_axes)


def _source_fidelity(plan, field, *, cancel=None):
    """Compare the trilinear nodal L/t maps directly against the source continuous control field."""
    check_axes = _source_check_axes(plan, field)
    coords = [a / 1000.0 for a in check_axes]
    for a, length in zip(coords, (field.L_domain, field.H_domain, field.Lz_domain)):
        if length is not None:
            a[-1] = length
    L_exact, t_exact = field.evaluate_box(*coords)
    L_flat, t_flat = L_exact.ravel(), t_exact.ravel()
    rel_L = np.empty_like(L_flat)
    rel_t = np.empty_like(t_flat)
    for sl, points in point_blocks(check_axes, 16384):
        sampled = plan.sample(points, walls=False, cancel=cancel)
        rel_L[sl] = np.abs(sampled["L"] / L_flat[sl] - 1.0)
        rel_t[sl] = np.abs(sampled["t"] / t_flat[sl] - 1.0)
    max_L, max_t = float(rel_L.max()), float(rel_t.max())
    shape = tuple(len(a) for a in check_axes)
    rel_L_3d, rel_t_3d = rel_L.reshape(shape), rel_t.reshape(shape)
    ctrl_dims = (len(field.ctrl_x), len(field.ctrl_y), 1 if field.ctrl_z is None else len(field.ctrl_z))
    varying_axes = set(_varying(field.L_ctrl)) | set(_varying(field.t_ctrl))
    refine_axes = []
    for d, name in enumerate("xyz"):
        if d not in varying_axes:
            continue
        under_ctrl = plan.L.shape[d] < ctrl_dims[d]
        axis_err = max(
            float(np.ptp(rel_L_3d, axis=d).max()) if shape[d] > 1 else 0.0,
            float(np.ptp(rel_t_3d, axis=d).max()) if shape[d] > 1 else 0.0,
        )
        if under_ctrl or axis_err > 0.01:
            refine_axes.append(name)
    if (max_L > 0.01 or max_t > 0.01) and not refine_axes:
        refine_axes = ["xyz"[d] for d in sorted(varying_axes)]
    return dict(
        source_relative_L=max_L,
        source_relative_t=max_t,
        refine_axes=refine_axes,
        passed=bool(max_L <= 0.01 and max_t <= 0.01),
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
