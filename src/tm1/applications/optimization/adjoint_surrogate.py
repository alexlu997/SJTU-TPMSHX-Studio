"""Layer B geometry, linear control interpolation and conservative control filters.

Lengths and walls are in mm. The solver uses SI units. The reference cell is
independent of the spatial controls in the continuous desktop configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256

import numpy as np
from scipy import sparse
from scipy.interpolate import CubicSpline
from scipy.sparse.linalg import splu

from tm1.applications.worker.study_protocol import NonsmoothError
from tm1.cpp_interface import _native_df, _native_geometry
from tm1.data_types.compute_config import GeometryConfig
from tm1.data_types.numeric_inputs import reject_boolean
from tm1.model_configs.df_domain import TRAIN_L, TRAIN_L_NODES, TRAIN_T, TRAIN_T_NODES
from tm1.model_configs.model_parameters import load_model_parameters, load_preparation_df_parameters
from tm1.physical_models.continuous_field import _cell_centres, control_axis
from tm1.physical_models._native_gateway import _native_continuous

VERSION = "geometry_surrogate_v1"
_GEOMETRY = load_model_parameters()["geometry"]
_DF = load_preparation_df_parameters()
_NODES = (np.array(TRAIN_L_NODES), np.array(TRAIN_T_NODES))


@lru_cache(maxsize=2)
def _coarea(topology):
    """Reproduce the 192^3 LevelTable. Fit both outputs on the same 513 knots."""
    n, bins = 192, 512
    step = 2.0 / bins
    phi = _native_geometry.phi_grid(topology, n)
    norm = np.zeros_like(phi)
    for axis in range(3):
        diff = (np.roll(phi, -1, axis) - np.roll(phi, 1, axis)) * (0.5 * n)
        norm += diff * diff
    slot = (np.abs(phi) / step).astype(np.int32).ravel()
    counts = np.bincount(slot, minlength=bins)
    gradient = np.bincount(slot, weights=np.sqrt(norm).ravel(), minlength=bins)
    volume = np.r_[0.0, np.cumsum(counts / (2.0 * n**3))]
    area = np.zeros(bins + 1)
    weight = np.zeros_like(area)
    for offset in range(-10, 10):
        j = np.arange(bins + 1) + offset
        j = np.where(j < 0, -1 - j, j)
        w = 10 - abs(offset + 0.5)
        area[j < bins] += gradient[j[j < bins]] * w
        weight[j < bins] += w
    area /= weight * (2 * n**3) * step
    levels = np.arange(bins + 1) * step
    table = np.stack([levels, volume, area]).astype("<f8")
    return CubicSpline(levels, table[1:].T), sha256(table).hexdigest()


def coarea_identity(topology):
    """Identify the exact table that defines the proxy geometry."""
    return dict(version=VERSION, topology=topology, table_sha256=_coarea(topology)[1])


def coarea_audit(topology):
    """Compare the surrogate with PhiIndex(128) on the fixed 161 by 121 grid."""
    length, wall = np.meshgrid(np.linspace(*TRAIN_L, 161), np.linspace(*TRAIN_T, 121), indexing="ij")
    ref = _native_geometry.standard_fields(topology, length, wall, GeometryConfig.k_s_W_mK, N=128)
    fields = geometry_surrogate_v1(topology, length, wall).fields
    errors = {}
    for key, value in (("epsilon", 2 * fields["eps_A"]), ("A_0", fields["A0_A"]),
                       ("D_h", fields["Dh_A"]), ("K_ss", fields["k_ss"])):
        diff = value / ref[key] - 1
        errors[key] = dict(max_abs=float(np.max(np.abs(diff))), rms=float(np.sqrt(np.mean(diff**2))))
    spline, _ = _coarea(topology)
    limits = _native_geometry.threshold(topology, np.array([TRAIN_T[0] / TRAIN_L[1], TRAIN_T[1] / TRAIN_L[0]]))
    slopes = spline(np.linspace(*limits, 50000), 1)
    return dict(**coarea_identity(topology), knots=513, delta=0,
                generator="phi_grid(192), 512 bins, reflected tent 10, not-a-knot cubic",
                L_bounds_mm=TRAIN_L, t_bounds_mm=TRAIN_T, level_bounds=limits.tolist(),
                slope_samples=len(slopes), nonpositive_volume_slopes=int(np.sum(slopes[:, 0] <= 0)),
                positive_area_slopes=int(np.sum(slopes[:, 1] > 0)), relative_to_phi128=errors)


@lru_cache(maxsize=3)
def _node_values(topology, per_cell):
    # The native values at the grid corners also define the HX bilinear
    # patches. The air clamp limits are a subset of these knots.
    length, wall = np.meshgrid(*_NODES, indexing="ij")
    air = (_native_df.gyroid_air_hx_sf(length, wall) if per_cell
           else _native_df.resolve_hx_v1(topology, "air", length, wall))
    return (*_native_df.fixed(topology, length, wall), air)


def _bracket(x, nodes, side):
    """Choose the right derivative at a knot by default, inward at endpoints."""
    i = np.clip(np.searchsorted(nodes, x, side=side) - 1, 0, len(nodes) - 2)
    width = nodes[i + 1] - nodes[i]
    weight = (x - nodes[i]) / width
    distance = nodes[i + 1] - x
    # fixed_df snaps only to the upper node (lower_bound). HX does not snap.
    snap = (distance > 0) & (distance <= _DF["bracket_relative_tolerance"] * np.maximum(1.0, abs(x)))
    return i, width, weight, snap


def _df_slopes(topology, L, t, side, per_cell_hx_transfer, *, snap=True):
    i, dl, u, snap_l = _bracket(L, _NODES[0], side)
    j, dt, v, snap_t = _bracket(t, _NODES[1], side)
    if not snap:
        snap_l, snap_t = np.zeros_like(L, dtype=bool), np.zeros_like(t, dtype=bool)
    slopes = {}
    for key, table in zip(("K", "cF", "air"), _node_values(topology, per_cell_hx_transfer), strict=True):
        p, q, r, s = table[i, j], table[i + 1, j], table[i, j + 1], table[i + 1, j + 1]
        x, y = (u, v) if key == "air" else (np.where(snap_l, 1, u), np.where(snap_t, 1, v))
        derivative = np.stack([((1 - y) * (q - p) + y * (s - r)) / dl,
                               ((1 - x) * (r - p) + x * (s - q)) / dt])
        if key != "air":
            derivative *= ~np.stack([snap_l, snap_t])
        slopes[key] = derivative
    return slopes, np.stack([i, j, snap_l, snap_t])


def _check_df_kinks(topology, L, t, slopes, branches, per_cell, air):
    # At a node compare the adjacent bilinear pieces, including the clamped air table.
    # In a snap band compare the flat fixed-DF law with its unsnapped continuation.
    snaps = branches[2:].astype(bool)
    knots = [np.isin(x, nodes[1:-1]) for x, nodes in zip((L, t), _NODES, strict=True)]
    if not (np.any(snaps) or np.any(knots)):
        return
    left, _ = _df_slopes(topology, L, t, "left", per_cell, snap=False)
    right, _ = _df_slopes(topology, L, t, "right", per_cell)
    affected = np.zeros_like(L, dtype=bool)
    witness = None
    for axis, (x, nodes) in enumerate(zip((L, t), _NODES, strict=True)):
        for key in ("K", "cF", "air") if air else ("K", "cF"):
            lo = left[key][axis]
            hi = np.where(snaps[axis], slopes[key][axis], right[key][axis])
            changed = (knots[axis] | snaps[axis]) & ~np.isclose(lo, hi, rtol=1e-8, atol=1e-16)
            affected |= changed
            if witness is None and np.any(changed):
                index = np.flatnonzero(changed)[0]
                distance = float(np.min(abs(nodes - x.flat[index])))
                witness = dict(branch="df_snap" if snaps[axis].flat[index] else "df_knot",
                               axis=("L", "t")[axis], coefficient=key, node_distance_mm=distance,
                               left_derivative=float(lo.flat[index]), right_derivative=float(hi.flat[index]),
                               jump=float(abs(hi.flat[index] - lo.flat[index])))
    if witness:
        raise NonsmoothError(stage="geometry", branch_policy="reject", affected_cells=int(affected.sum()), **witness)


@dataclass
class Geometry:
    fields: dict
    derivatives: dict
    branches: np.ndarray
    node_distance_mm: tuple[float, float]

    def df_patches(self):
        """Report active DF intervals. The air clamp limits coincide with DF nodes."""
        cells, counts = np.unique(self.branches[:2].reshape(2, -1).T, axis=0, return_counts=True)
        return [dict(L_mm=TRAIN_L_NODES[i:i+2], t_mm=TRAIN_T_NODES[j:j+2], cells=int(n))
                for (i, j), n in zip(cells, counts, strict=True)]

    def vjp(self, gradients, *, partial_reference=None, reference_derivatives=None):
        """Pull back fields and optional scalar reference Jacobians to L,t in mm."""
        result = np.zeros((2, *self.fields["L"].shape))
        for key, derivative in self.derivatives.items():
            result += gradients["d_" + key if key.startswith("scale_") else key] * derivative
        if reference_derivatives is not None:
            for key, derivative in reference_derivatives.items():
                result += partial_reference[key] * derivative
        return result


def geometry_surrogate_v1(topology, L_mm, t_mm, *, fluids=("air", "water"),
                          k_s=GeometryConfig.k_s_W_mK, delta=0.0, side="right", branch_policy="one_sided",
                          k_s_W_mK=None, desktop_hx_v1=True, df_scales=None, per_cell_hx_transfer=False):
    """Evaluate one consistent smooth coarea map and exact piecewise DF/HX laws.

    At grid nodes, side selects the adjacent patch outside the DF snap band.
    In the open snap band the snapped coordinate has zero DF derivative.
    Supply the prepared (K, F) factors per side for scalar DF corrections.
    The desktop resolver returns F only. Desktop K stays at unity.
    """
    if k_s_W_mK is not None:
        k_s = k_s_W_mK
    reject_boolean((k_s, delta, L_mm, t_mm))
    if topology not in ("Gyroid", "Diamond") or delta != 0 or not np.isfinite(k_s) or k_s <= 0:
        raise ValueError("expected Gyroid or Diamond at zero offset and positive conductivity")
    if len(fluids) != 2 or set(fluids) - {"air", "water", "sco2", "co2"} or side not in ("left", "right"):
        raise ValueError("invalid fluids or knot side")
    if branch_policy not in ("one_sided", "reject"):
        raise ValueError("invalid DF branch policy")
    if per_cell_hx_transfer and (desktop_hx_v1 or topology != "Gyroid" or tuple(fluids) != ("air", "water")):
        raise ValueError("invalid per-cell HX policy")
    if df_scales is None:
        df_scales = ((1., 1.), (1., 1.))
    scales = np.asarray(reject_boolean(df_scales), dtype=float)
    if scales.shape != (2, 2) or not np.all(np.isfinite(scales) & (scales > 0)):
        raise ValueError("invalid prepared DF scales")
    if desktop_hx_v1 and np.any(scales != 1):
        raise ValueError("desktop HX uses field factors and unit scalar scales")
    L, t = np.broadcast_arrays(np.asarray(L_mm, dtype=float), np.asarray(t_mm, dtype=float))
    for x, (lo, hi) in zip((L, t), (TRAIN_L, TRAIN_T), strict=True):
        if not x.size or not np.all((x >= lo) & (x <= hi)):
            raise ValueError("geometry outside the fixed DF domain")
    spline, _ = _coarea(topology)
    a, b = _GEOMETRY["level_set_coefficients"][topology]
    _, chi1 = _GEOMETRY["solid_tortuosity"][topology]
    ratio = t / L
    level = _native_geometry.threshold(topology, ratio)
    dlevel = (a + 2 * b * ratio) * np.stack([-t / L**2, 1 / L])
    volume, surface = np.moveaxis(spline(level), -1, 0)
    dv, ds = np.moveaxis(spline(level, 1), -1, 0)
    eps = 1 - 2 * volume
    deps = -2 * dv * dlevel
    length = L * 1e-3
    dlength = np.zeros_like(dlevel)
    dlength[0] = 1e-3
    area = surface / length
    darea = (ds * dlevel - area * dlength) / length
    diameter = 2 * eps / area
    ddiameter = (2 * deps - diameter * darea) / area
    material = _native_geometry.material_fields(topology, eps, k_s)
    dk = -k_s * (material["chi_s"] + (1 - eps) * chi1) * deps
    fields = dict(L=length, k_ss=material["K_ss"])
    jac = dict(L=dlength, k_ss=dk)

    K, cF = _native_df.fixed(topology, L, t)
    fields.update(K=K, cF=cF)
    slopes, branches = _df_slopes(topology, L, t, side, per_cell_hx_transfer)
    if branch_policy == "reject":
        air = "air" in fluids and (desktop_hx_v1 or per_cell_hx_transfer)
        _check_df_kinks(topology, L, t, slopes, branches, per_cell_hx_transfer, air)
    jac.update(K=slopes["K"], cF=slopes["cF"])
    for label, fluid, (sk, sf) in zip("AB", fluids, scales, strict=True):
        factor = np.full_like(L, sf)
        if desktop_hx_v1:
            factor = _native_df.resolve_hx_v1(topology, fluid, L, t)
        elif per_cell_hx_transfer and fluid == "air":
            factor = _native_df.gyroid_air_hx_sf(L, t)
        air_patch = fluid == "air" and (desktop_hx_v1 or per_cell_hx_transfer)
        for key, value, derivative in (
            ("eps", eps / 2, deps / 2), ("A0", area, darea), ("Dh", diameter, ddiameter),
            ("scale_F", factor, slopes["air"] if air_patch else np.zeros_like(dlevel)),
            ("scale_K", np.full_like(L, sk), np.zeros_like(dlevel)),
        ):
            fields[key + "_" + label] = value
            jac[key + "_" + label] = derivative
    distances = tuple(float(np.min(abs(x[..., None] - nodes))) for x, nodes in zip((L, t), _NODES, strict=True))
    return Geometry({k: np.asarray(v, order="C") for k, v in fields.items()}, jac, branches, distances)


class HelmholtzFilter:
    """Use dual cell volumes and a symmetric zero-flux finite-volume stiffness."""

    def __init__(self, shape, domain_m, radius_m):
        if not np.isfinite(radius_m) or radius_m < 0 or min(shape) < 2:
            raise ValueError("invalid filter radius or control counts")
        if len(domain_m) != len(shape) or not np.all(np.isfinite(domain_m)) or min(domain_m) <= 0:
            raise ValueError("invalid domain")
        self.shape = tuple(shape)
        self.mass = np.ones(shape)
        indices = np.arange(self.mass.size).reshape(shape)
        widths = []
        for axis, (size, length) in enumerate(zip(shape, domain_m, strict=True)):
            step = length / (size - 1)
            width = np.full(size, step)
            width[[0, -1]] *= 0.5
            widths.append((width, step))
            np.moveaxis(self.mass, axis, -1)[:] *= width
        matrix = sparse.diags(self.mass.ravel(), format="csc")
        for axis, (width, step) in enumerate(widths):
            # Each interior face contributes area / distance times (xi - xj)^2.
            ids = np.moveaxis(indices, axis, -1)
            left, right = ids[..., :-1].ravel(), ids[..., 1:].ravel()
            face = (np.moveaxis(self.mass, axis, -1) / width)[..., :-1].ravel()
            weight = radius_m**2 * face / step
            matrix += sparse.csc_matrix((np.r_[weight, weight, -weight, -weight],
                                         (np.tile(np.r_[left, right], 2), np.r_[left, right, right, left])),
                                        shape=matrix.shape)
        self._lu = splu(matrix)

    def apply(self, x):
        x = np.asarray(x, dtype=float)
        offset = x.flat[0]
        return offset + self._lu.solve((self.mass * (x - offset)).ravel()).reshape(self.shape)

    def transpose(self, g):
        g = np.asarray(g, dtype=float)
        result = self.mass * self._lu.solve(g.ravel(), trans="T").reshape(self.shape)
        # Transpose the offset in apply, including the finite solve error.
        result.flat[0] += np.sum(g - result)
        return result


class TensorLinear:
    """Use the same native cell centres and tensor sampler as ContinuousFieldConfig."""

    def __init__(self, shape, domain_m, widths):
        self.nodes = tuple(control_axis(n, d) for n, d in zip(shape, domain_m, strict=True))
        self.centres = tuple(_cell_centres(len(w), d, w) for d, w in zip(domain_m, widths, strict=True))
        self.weights = []
        for nodes, centres in zip(self.nodes, self.centres, strict=True):
            self.weights.append(np.array([np.interp(centres, nodes, row) for row in np.eye(len(nodes))]))

    def apply(self, controls, bounds):
        values = _native_continuous.tensor_sample(self.nodes, controls, 1, self.centres, bounds)
        return values, (values > bounds[0]) & (values < bounds[1])

    def transpose(self, g, mask):
        values = g * mask
        for axis, weights in enumerate(self.weights):
            values = np.moveaxis(np.tensordot(weights, values, axes=(1, axis)), 0, axis)
        return values
