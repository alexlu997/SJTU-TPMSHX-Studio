"""Optimize a continuous desktop heat exchanger with the research adjoint.

Run python -m tm1.applications.optimization.adjoint_design --help for the
offline benchmark. The surrogate never produces a solver result archive.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter
from uuid import uuid4

import numpy as np
import scipy
from scipy.optimize import minimize, nnls

from tm1.applications.optimization import field_smoothness, phase_bundle
from tm1.applications.optimization.adjoint_surrogate import (
    VERSION, Geometry, HelmholtzFilter, TensorLinear, coarea_audit, coarea_identity, geometry_surrogate_v1,
)
from tm1.applications.worker import study_protocol
from tm1.cpp_interface import extensions
from tm1.data_types.compute_config import (
    ComputeConfig, FluidConfig, GeometryConfig, PartialBCConfig, SolverConfig, ZoneInputConfig,
)
from tm1.data_types.portable_data import mutable_data
from tm1.data_types.numeric_inputs import reject_boolean
from tm1.model_configs.df_domain import TRAIN_L, TRAIN_T
from tm1.preprocess.desktop_hx import desktop_config, resources_sha256
from tm1.run_control.cancellation import CancelledError
from tm1.solvers.adjoint import METRICS, cancel_token as native_cancel_token, prepare_adjoint

OBJECTIVES = ("Q_adv_A", "dP_A", "dP_B")
DOMAIN_M = (0.060, 0.030, 0.030)
_STAGE_FORMAT = "tm1.adjoint-stage/2"
_UNITS = dict(zip(METRICS[:6], ("W", "W", "Pa", "Pa", "K", "K"), strict=True))
_DEFAULTS = study_protocol.ADJOINT_DEFAULTS


@dataclass(frozen=True)
class Settings:
    grid: tuple[int, int, int] = (24, 12, 12)
    shape: tuple[int, int, int] = (8, 8, 8)
    topology: str = "Gyroid"
    initial_mm: tuple[float, float] = (7.251, 0.48)
    L_bounds: tuple[float, float] = (7.02, 7.60)
    t_bounds: tuple[float, float] = (0.40, 0.499)
    t_min: float = 0.405
    r_L: float = 0.008
    r_t: float = 0.006
    max_grad_L: float | None = 0.035
    max_grad_t: float | None = 0.005
    smooth_weight: float = 0.002
    penalty: float = 2.0
    pressure_factor: tuple[float, float] = (1.0, 1.0)

    @property
    def bounds(self):
        return self.L_bounds, (max(self.t_min, self.t_bounds[0]), self.t_bounds[1])

    @property
    def spec(self):
        nx, ny, nz = self.shape
        return dict(n_ctrl_x=nx, n_ctrl_y=ny, n_ctrl_z=nz, symmetric_y=False, spline_order=1,
                    L_bounds=list(self.bounds[0]), t_bounds=list(self.bounds[1]))

    @property
    def limits(self):
        return dict(kind=field_smoothness.KIND, **{
            k: getattr(self, k) for k in ("max_grad_L", "max_grad_t") if getattr(self, k) is not None
        })

    def __post_init__(self):
        if (len(self.shape) != 3 or len(self.grid) != 3 or
                any(type(n) is not int or n < 2 for n in (*self.grid, *self.shape))):
            raise ValueError("expected a volume and a three-dimensional control grid")
        if self.topology not in ("Gyroid", "Diamond"):
            raise ValueError("invalid topology")
        pairs = (self.initial_mm, self.L_bounds, self.t_bounds, self.pressure_factor)
        if (any(len(pair) != 2 for pair in pairs) or self.t_bounds[0] <= 0
                or any(type(v) is bool or not np.isfinite(v) for pair in pairs for v in pair)
                or any(type(v) is bool or not np.isfinite(v) or v < 0
                       for v in (self.r_L, self.r_t, self.t_min, self.smooth_weight, self.penalty))):
            raise ValueError("invalid design settings")
        for x, (lo, hi), domain in zip(self.initial_mm, self.bounds, (TRAIN_L, TRAIN_T), strict=True):
            if not domain[0] <= lo < x < hi <= domain[1]:
                raise ValueError("expected an interior uniform start in the DF domain")
        if self.t_min <= 0 or self.penalty <= 0 or min(self.pressure_factor) < 1:
            raise ValueError("invalid thickness, pressure limits or penalty")
        field_smoothness.normalize_smoothness(self.limits)


def _with_controls(config, controls):
    spec = dict(config.zones.config, x_decision=np.asarray(controls).ravel().tolist())
    return replace(config, zones=replace(config.zones, config=spec))


def compute_config(settings, controls, *, base_config: ComputeConfig | None = None):
    """Keep the nominal reference cell fixed. Only x_decision varies."""
    zones = ZoneInputConfig(enabled=True, axis="continuous",
                            config=dict(settings.spec, x_decision=np.asarray(controls).ravel().tolist()))
    if base_config is not None:
        if not base_config.is_3d or base_config.geometry.delta_levelset != 0:
            raise ValueError("expected a 3D baseline with delta_levelset=0")
        return replace(deepcopy(base_config), zones=zones).validate()
    nx, ny, nz = settings.grid
    lx, ly, lz = DOMAIN_M
    return desktop_config(ComputeConfig(
        geometry=GeometryConfig(tpms=settings.topology, L_dom_m=lx, H_dom_m=ly, Lz_m=lz, delta_levelset=0.0),
        solver=SolverConfig(Nx=nx, Ny=ny, Nz=nz, max_iter_simple=5000),
        fluid_A=FluidConfig(type="air", u_mps=8.0, T_in_K=350.0, P_in_Pa=2e5),
        fluid_B=FluidConfig(type="water", u_mps=0.1, T_in_K=320.0, P_in_Pa=2e6),
        bc_A=PartialBCConfig(dir=0, in_ctr=ly/2, in_w=ly, out_ctr=ly/2, out_w=ly),
        bc_B=PartialBCConfig(dir=3, in_ctr=lx/2, in_w=lx, out_ctr=lx/2, out_w=lx),
        zones=zones,
    ))


def _grid(config):
    return tuple(getattr(config.solver, "N" + a) for a in "xyz")


def _domain(config):
    g = config.geometry
    return g.L_dom_m, g.H_dom_m, g.Lz_m


def _settings(settings, base, field_spec):
    if base is not None:
        if not base.is_3d or base.geometry.delta_levelset != 0:
            raise ValueError("expected a 3D baseline with delta_levelset=0")
        base.validate()
        if field_spec is None and settings is None:
            field_spec = (_DEFAULTS["field_spec"] if not base.zones.enabled else
                          {k: v for k, v in base.zones.config.items() if k != "x_decision"})
        settings = replace(settings or Settings(), grid=_grid(base), topology=base.geometry.tpms)
    settings = settings or Settings()
    if field_spec is not None:
        study_protocol.validate(field_spec, "FieldSpec", "task.field_spec")
        study_protocol._adjoint_grid(list(settings.grid), field_spec)
        settings = replace(settings, shape=tuple(field_spec["n_ctrl_" + a] for a in "xyz"),
                           L_bounds=tuple(field_spec["L_bounds"]), t_bounds=tuple(field_spec["t_bounds"]))
    if base is not None and field_spec is None:
        study_protocol._adjoint_grid(list(settings.grid), settings.spec)
    return settings


def _check_resources(config, spec, prepared):
    """Count pressure, internal MAC faces, open exits and pressure borders."""
    shape = list(prepared["shape"])
    cells = int(np.prod(shape))
    common = cells + sum(cells - cells // n for n in shape)
    flow = [
        common + int(np.count_nonzero(side["outlet_opening"] > 0)) + (fluid.type in ("air", "sco2", "co2"))
        for side, fluid in zip(prepared["sides"], (config.fluid_A, config.fluid_B), strict=True)
    ]
    study_protocol.validate_adjoint_resources(spec, shape, flow, 3 * cells + sum(flow))
    return tuple(shape)


@dataclass
class Evaluation:
    x: np.ndarray
    controls: np.ndarray
    geometry: Geometry
    sampled_mm: tuple[np.ndarray, np.ndarray]
    metrics: dict
    diagnostics: dict
    jacobian: np.ndarray | None
    smooth: float
    smooth_gradient: np.ndarray
    max_grad: tuple[float, float]

    @property
    def values(self):
        return np.array([self.metrics[k] for k in OBJECTIVES])


class DesignProblem:
    """Map normalized independent controls to SI solver fields and pull back derivatives."""

    def __init__(self, settings=None, *, base_config: ComputeConfig | None = None, field_spec=None,
                 branch_policy="one_sided", preconditioner="frozen", cpu_threads=1):
        settings = self.settings = _settings(settings, base_config, field_spec)
        if branch_policy not in ("one_sided", "reject") or type(cpu_threads) is not int or not 1 <= cpu_threads <= 64:
            raise ValueError("invalid solver policy")
        self.policy = dict(branch_policy=branch_policy, preconditioner=preconditioner,
                           second_order_upwind=False, primal_tol=1e-12, cpu_threads=cpu_threads,
                           controlled_benchmark=False)
        self.lo, hi = field_smoothness.bounds(settings.spec)
        self.span = hi - self.lo
        uniform = np.repeat(settings.initial_mm, self.lo.size // 2)
        self.x0 = (uniform - self.lo) / self.span
        self.config = compute_config(settings, uniform, base_config=base_config)
        self.domain_m = _domain(self.config)
        self.case = prepare_adjoint(self.config, **{k: v for k, v in self.policy.items() if k != "branch_policy"})
        self.actual_grid = _check_resources(self.config, settings.spec, self.case.prepared)
        self.filters = [HelmholtzFilter(settings.shape, self.domain_m, r) for r in (settings.r_L, settings.r_t)]
        self.sampler = TensorLinear(settings.shape, self.domain_m, self.case.prepared["widths"])

    def filtered(self, x):
        x = np.asarray(reject_boolean(x), dtype=float)
        if x.shape != self.x0.shape or not np.all((x >= 0) & (x <= 1)):
            raise ValueError("expected normalized controls in [0, 1]")
        raw = (self.lo + self.span * x).reshape(2, *self.settings.shape)
        return np.stack([f.apply(row) for f, row in zip(self.filters, raw, strict=True)])

    def _pullback(self, control_grad):
        return self.span * np.stack([f.transpose(g) for f, g in zip(self.filters, control_grad, strict=True)]).ravel()

    def _smoothness(self, controls):
        smooth, gradient = field_smoothness.slope_penalty(controls, self.domain_m, self.settings.limits)
        return float(smooth * self.settings.smooth_weight), self._pullback(gradient * self.settings.smooth_weight)

    def _geometry(self, x, *, values_only=False):
        ctrl = self.filtered(x)
        field = phase_bundle.field(_with_controls(self.config, ctrl).to_dict())
        maxima = tuple(field_smoothness.gradient_certificate(field, k)[0] for k in ("L", "t"))
        sampled = [self.sampler.apply(a, b) for a, b in zip(ctrl, self.settings.bounds, strict=True)]
        sampled_mm = tuple(pair[0] for pair in sampled)
        geometry = geometry_surrogate_v1(self.settings.topology, *sampled_mm,
                                         fluids=(self.config.fluid_A.type, self.config.fluid_B.type),
                                         k_s_W_mK=self.config.geometry.k_s_W_mK,
                                         branch_policy="one_sided" if values_only else self.policy["branch_policy"],
                                         desktop_hx_v1=self.config.flags.desktop_hx_v1,
                                         df_scales=[s["scales"][:2] for s in self.case.prepared["sides"]],
                                         per_cell_hx_transfer=self.config.flags.per_cell_hx_transfer)
        return ctrl, maxima, sampled, geometry

    def evaluate(self, x, *, values_only=False, cancel=None, on_stage=None):
        ctrl, maxima, sampled, geometry = self._geometry(x, values_only=values_only)
        result = self.case.solve(OBJECTIVES, surrogate_fields=geometry.fields, values_only=values_only,
                                 options={"branch_policy": self.policy["branch_policy"]}, cancel=cancel)
        if result["status"] == "cancelled":
            raise CancelledError("Adjoint cancelled")
        policy = self.policy["branch_policy"]
        diag = dict(result["diagnostics"], **result["meta"], df_side="right" if policy == "one_sided" else None)
        if result["status"] == "nonsmooth":
            branch = diag.get("branch", result["reason"])
            stage = ("enthalpy" if "enthalpy" in branch else "thermal" if "thermal" in branch
                     else "flow" if "branch" in diag else "replay")
            details = {}
            if "side" in diag:
                details["side"] = diag["side"]
            if branch + "_active_margin" in diag:
                details["active_margin"] = diag[branch + "_active_margin"]
            if "branch_flux_kg_s" in diag:
                details.update(flux_kg_s=diag["branch_flux_kg_s"], roundoff_kg_s=diag["branch_roundoff_kg_s"])
            raise study_protocol.NonsmoothError(stage=stage, branch=branch, branch_policy=policy, **details)
        if result["status"] != "ok" or result["source"] != "geometry_surrogate_v1":
            raise RuntimeError((result["status"], result["reason"], diag))
        if on_stage:
            on_stage("replay")
        if (not 0 <= diag["replay_defect"] <= 1e-10 or result["has_partial_gradient"]
                or (not values_only and not 0 <= diag["linear_residual"] <= 1e-10)):
            raise RuntimeError("adjoint residual gate failed")
        jacobian = None
        if not values_only:
            if on_stage:
                on_stage("adjoint")
            flow = [int(diag["dof_" + label]) for label in "AB"]
            total = int(diag.get("variables", sum(flow) + 3 * np.prod(self.actual_grid)))
            study_protocol.validate_adjoint_resources(self.settings.spec, list(self.actual_grid), flow, total)
            rows = []
            for key in OBJECTIVES:
                # Layer A includes the fixed-mass inlet capacity term. The reference cell stays fixed.
                g = geometry.vjp(result["gradients"][key])
                rows.append(self._pullback([self.sampler.transpose(a, mask)
                                            for a, (_, mask) in zip(g, sampled, strict=True)]))
            jacobian = np.stack(rows)
        metrics = {name: result["values"][name] for name in METRICS[:6]}
        if not np.isfinite(list(metrics.values())).all() or (jacobian is not None and not np.isfinite(jacobian).all()):
            raise RuntimeError("nonfinite adjoint result")
        sampled_mm = tuple(pair[0] for pair in sampled)
        return Evaluation(np.array(x), ctrl, geometry, sampled_mm, metrics, diag, jacobian,
                          *self._smoothness(ctrl), maxima)


@dataclass(frozen=True)
class Merit:
    """Use a fixed augmented Lagrangian for all accepted steps in one run."""

    Q_ref: float
    limits: np.ndarray
    multipliers: np.ndarray
    penalty: float

    @classmethod
    def at_start(cls, first, settings):
        Q, *pressures = first.values
        limits = np.array(pressures) * settings.pressure_factor
        if min(Q, *limits) <= 0:
            raise ValueError("positive heat duty and pressure limits required")
        # Project the initial ascent onto the active pressure cone. Leave
        # room for curvature and for the difference from the voxel geometry.
        active = np.array(settings.pressure_factor) == 1
        weights = np.zeros(2)
        if active.any():
            slopes = first.jacobian[1:] / limits[:, None]
            weights[active] = 1.2 * nnls(slopes[active].T, first.jacobian[0] / Q)[0]
        return cls(Q, limits, weights, settings.penalty)

    def constraints(self, point):
        return point.values[1:] / self.limits - 1.0

    def value(self, point):
        w = np.maximum(0.0, self.multipliers + self.penalty * self.constraints(point))
        augmented = np.sum(w**2 - self.multipliers**2) / (2 * self.penalty)
        return float(-point.values[0] / self.Q_ref + point.smooth + augmented)

    def gradient(self, point):
        w = np.maximum(0.0, self.multipliers + self.penalty * self.constraints(point))
        return (point.smooth_gradient - point.jacobian[0] / self.Q_ref
                + (w / self.limits) @ point.jacobian[1:])

    def feasible(self, point, settings):
        return bool(np.all(self.constraints(point) <= 0.0)) and all(
            limit is None or value <= limit
            for value, limit in zip(point.max_grad, (settings.max_grad_L, settings.max_grad_t), strict=True)
        )


@dataclass
class Optimization:
    settings: Settings
    method: str
    merit: Merit
    first: Evaluation
    best: Evaluation
    history: list
    termination: str
    baseline_config: ComputeConfig
    candidate_config: ComputeConfig | None
    evaluations: int
    checkpoint: dict
    curvature_reset: bool


class DesignCancel:
    """Share one cancellation request with Python and the native adjoint."""

    def __init__(self):
        self.native = native_cancel_token()
        self._event = Event()

    def cancel(self):
        self._event.set()
        self.native.cancel()

    def is_set(self):
        return self._event.is_set()


def _cancelled(token):
    if callable(token):
        return token()
    return hasattr(token, "is_set") and token.is_set()


def _check_cancel(token):
    if _cancelled(token):
        raise CancelledError("Design cancelled")


def _sample_hash(sampled):
    digest = sha256()
    for array in sampled:
        digest.update(np.asarray(array.shape, dtype="<i8"))
        digest.update(np.ascontiguousarray(array, dtype="<f8"))
    return digest.hexdigest()


def _record(point, merit, settings, previous, backtracks, step, evaluation, elapsed_ms):
    branches = abs(point.geometry.branches - previous.geometry.branches)
    diag = dict(point.diagnostics)
    for key in ("active_fingerprint", "branch_fingerprint"):
        diag[key] = diag[key + "_str"]
    study_protocol.validate(diag["df_side"], "AdjointDFSide?", "trace.df_side")
    controls = point.controls.ravel().tolist()
    return dict(seq=step + 1, step=step, evaluation=evaluation, source=VERSION, elapsed_ms=elapsed_ms,
                control_sha256=phase_bundle.digest(controls), sampled_sha256=_sample_hash(point.sampled_mm),
                **{f"{k}_{unit}": point.metrics[k] for k, unit in _UNITS.items()},
                replay_defect=diag["replay_defect"], linear_residual=diag["linear_residual"],
                iterations_by_rhs={k: int(diag["iterations_" + k]) for k in OBJECTIVES},
                active_fingerprint=diag["active_fingerprint"], branch_fingerprint=diag["branch_fingerprint"],
                metrics=point.metrics, merit=merit.value(point), heat_objective=-point.values[0] / merit.Q_ref,
                feasible=merit.feasible(point, settings), pressure_residuals=merit.constraints(point).tolist(),
                penalties=dict(smooth=point.smooth, pressure=merit.value(point) + point.values[0] / merit.Q_ref
                               - point.smooth),
                max_grad_L=point.max_grad[0], max_grad_t=point.max_grad[1],
                df_side=diag["df_side"], df_patches=point.geometry.df_patches(),
                node_distance_mm=point.geometry.node_distance_mm,
                df_crossings=int(branches[:2].sum()), snap_changes=int(branches[2:].sum()),
                backtracks=backtracks, diagnostics=diag, controls_mm=controls, x=point.x.tolist())


def _summary(row):
    return {k: v for k, v in row.items() if k not in ("controls_mm", "x", "diagnostics")}


def _branch_hash(point):
    return phase_bundle.digest([point.diagnostics["branch_fingerprint_str"],
                                point.diagnostics["active_fingerprint_str"],
                                sha256(np.ascontiguousarray(point.geometry.branches, dtype="<i8")).hexdigest()])


def _merit_state(merit):
    return dict(Q_ref=float(merit.Q_ref), limits=merit.limits.tolist(),
                multipliers=merit.multipliers.tolist(), penalty=merit.penalty)


def _checkpoint(history, current, merit, policy, input_hash, parent_hash, restarts, evaluations, steps, budget):
    row = history[-1]
    state = dict(step=row["step"], seq=row["seq"], best_step=row["step"], parent_hash=parent_hash,
                 input_sha256=input_hash, x=row["x"], controls_mm=row["controls_mm"],
                 sampled_sha256=row["sampled_sha256"], objective=row["merit"], diagnostics=row["diagnostics"],
                 branch_hash=_branch_hash(current), **_merit_state(merit),
                 evaluations=evaluations, used_budget=evaluations, max_steps=steps, max_evaluations=budget,
                 phase="checkpoint", solver_policy=policy, restart_count=restarts, curvature_reset=restarts > 0,
                 trace_prefix_sha256=phase_bundle.digest([_summary(r) for r in history]), history=history.copy())
    state["checkpoint_sha256"] = phase_bundle.digest(state)
    return state


def _read_checkpoint(state):
    if not isinstance(state, dict):
        raise ValueError("invalid checkpoint")
    record = deepcopy(state)
    digest = record.pop("checkpoint_sha256", None)
    if digest != phase_bundle.digest(record):
        raise ValueError("checkpoint changed")
    record["checkpoint_sha256"] = digest
    return record


def _restore(record, input_hash, steps, budget, settings):
    """Validate the local prefix before charging the replay evaluation."""
    if record.get("input_sha256") != input_hash:
        raise ValueError("frozen input changed")
    history = record["history"]
    used = record["evaluations"]
    if (not history or record["step"] != len(history) - 1 or record["seq"] != len(history)
            or record["step"] > steps or record["best_step"] != record["step"]
            or record["phase"] != "checkpoint" or record["objective"] != history[-1]["merit"]
            or record["sampled_sha256"] != history[-1]["sampled_sha256"]
            or record["trace_prefix_sha256"] != phase_bundle.digest([_summary(r) for r in history])
            or record["max_steps"] != steps or record["max_evaluations"] != budget
            or type(used) is not int or used != record["used_budget"] or used < history[-1]["evaluation"]
            or (budget is not None and used >= budget)
            or any(r["step"] != i or r["seq"] != i + 1 or r["source"] != VERSION or not r["feasible"]
                   or r["control_sha256"] != phase_bundle.digest(r["controls_mm"])
                   or (i and (r["evaluation"] <= history[i-1]["evaluation"]
                              or r["metrics"]["Q_adv_A"] <= history[i-1]["metrics"]["Q_adv_A"]
                              or r["merit"] >= history[i-1]["merit"]))
                   for i, r in enumerate(history))):
        raise ValueError("invalid checkpoint prefix or exhausted evaluation budget")
    merit = Merit(record["Q_ref"], np.array(record["limits"]), np.array(record["multipliers"]), record["penalty"])
    first = history[0]["metrics"]
    if (merit.Q_ref != first["Q_adv_A"] or merit.penalty != settings.penalty
            or not np.array_equal(merit.limits, np.array([first[k] for k in OBJECTIVES[1:]]) * settings.pressure_factor)
            or merit.multipliers.shape != (2,) or np.any(merit.multipliers < 0)):
        raise ValueError("checkpoint merit differs from baseline")
    return history, used, merit


def _check_replay(state, current, merit, settings):
    row = state["history"][-1]
    if (not np.array_equal(current.x, row["x"])
            or not np.array_equal(current.controls.ravel(), row["controls_mm"])
            or state["controls_mm"] != row["controls_mm"]
            or _sample_hash(current.sampled_mm) != state["sampled_sha256"]
            or _branch_hash(current) != state["branch_hash"]
            or any(not np.isclose(current.metrics[k], row["metrics"][k], rtol=1e-10, atol=1e-12) for k in _UNITS)
            or not np.isclose(merit.value(current), state["objective"], rtol=1e-10, atol=1e-12)
            or not merit.feasible(current, settings)):
        raise ValueError("checkpoint replay mismatch")


def _baseline(problem, row):
    """Restore the initial archive inputs without another solver evaluation."""
    x = np.array(row["x"])
    controls, maxima, sampled, geometry = problem._geometry(x)
    return Evaluation(x, controls, geometry, tuple(v for v, _ in sampled), row["metrics"],
                      row["diagnostics"], None, *problem._smoothness(controls), maxima)


class _Restart(Exception):
    """Leave the solver before it updates its Hessian with a rejected step."""


class _Stop(Exception):
    """Stop at an evaluation boundary. Keep the last committed controls."""


def optimize_design(settings=None, *, method="L-BFGS-B", steps=None, progress=None, base_config=None,
                    field_spec=None, branch_policy="one_sided", preconditioner="frozen", cpu_threads=1,
                    max_evaluations=None, on_stage=None, on_evaluation=None, on_accepted=None,
                    resume_state=None, cancel_token=None, pause_check=None):
    """Run the search. Use DesignCancel for cancellation during a native solve.

    on_stage receives a heartbeat. on_evaluation receives the cumulative count
    before each solve. on_accepted receives (summary, controls_mm, checkpoint).
    Return the latest checkpoint on pause. Do not pause before the initial row.
    A restart consumes one evaluation and emits no duplicate accepted row.
    """
    _check_cancel(cancel_token)
    resumed = resume_state is not None
    if resumed:
        resume_state = _read_checkpoint(resume_state)
    if steps is None:
        steps = resume_state["max_steps"] if resumed else _DEFAULTS["adjoint"]["steps"]
    if max_evaluations is None:
        if resumed:
            max_evaluations = resume_state["max_evaluations"]
        elif base_config is not None:
            max_evaluations = _DEFAULTS["adjoint"]["max_evaluations"]
    if method not in ("L-BFGS-B", "SLSQP") or type(steps) is not int or steps < 1:
        raise ValueError("expected L-BFGS-B or SLSQP and a positive step budget")
    if resumed and method != "L-BFGS-B":
        raise ValueError("only L-BFGS-B supports resume")
    if max_evaluations is not None and (type(max_evaluations) is not int or max_evaluations <= steps):
        raise ValueError("insufficient evaluation budget")
    if base_config is not None and (steps > study_protocol.LIMITS["adjoint_max_steps"]
            or max_evaluations > study_protocol.LIMITS["adjoint_max_evaluations"]):
        raise ValueError("invalid study budget")

    started = perf_counter()
    history = resume_state["history"] if resumed else []
    evaluations = resume_state["evaluations"] if resumed else 0
    restarts = resume_state["restart_count"] + 1 if resumed else 0
    prior_ms = history[-1]["elapsed_ms"] if history else 0
    heartbeat = 0
    parent_hash = None
    if isinstance(cancel_token, DesignCancel):
        native = cancel_token.native
    elif callable(cancel_token) or hasattr(cancel_token, "is_set"):
        native = None
    else:
        native = cancel_token

    def elapsed():
        return prior_ms + int((perf_counter() - started) * 1000)

    def stage(name):
        nonlocal heartbeat
        _check_cancel(cancel_token)
        if on_stage:
            heartbeat += 1
            on_stage(dict(stage=name, seq=heartbeat, accepted_steps=max(0, len(history) - 1), max_steps=steps,
                          evaluations=evaluations, max_evaluations=max_evaluations, last_committed_seq=len(history),
                          elapsed_ms=elapsed(), curvature_reset=resumed, restart_count=restarts))
            _check_cancel(cancel_token)

    def boundary():
        _check_cancel(cancel_token)
        if history and pause_check and pause_check():
            _check_cancel(cancel_token)
            raise _Stop("paused")

    stage("preparing")
    problem = DesignProblem(settings, base_config=base_config, field_spec=field_spec, branch_policy=branch_policy,
                            preconditioner=preconditioner, cpu_threads=cpu_threads)
    settings = problem.settings
    scale = problem.x0.size
    if method == "SLSQP" and scale > 256:
        raise ValueError("SLSQP is for small comparisons only")
    policy = dict(problem.policy, coarea=coarea_identity(settings.topology), resources_sha256=resources_sha256(),
                  solver_sha256=extensions.load("solver", os.environ.get("TPMSHX_NATIVE_SOLVER_EXTENSION")).sha256)
    input_hash = phase_bundle.digest([method, asdict(settings), problem.config.to_dict(),
                                      problem.actual_grid, policy, steps, max_evaluations])
    if resumed:
        history, evaluations, merit = _restore(resume_state, input_hash, steps, max_evaluations, settings)
        parent_hash = resume_state["checkpoint_sha256"]

    def solve(x, *, values_only=False, replay=False):
        nonlocal evaluations
        _check_cancel(cancel_token)
        if max_evaluations is not None and evaluations >= max_evaluations:
            raise _Stop("evaluation_budget")
        if history and not replay:
            stage("line_search")
            boundary()
        evaluations += 1
        if on_evaluation:
            on_evaluation(evaluations)
        stage("primal")
        point = problem.evaluate(x, values_only=values_only, cancel=native, on_stage=stage)
        _check_cancel(cancel_token)
        return point

    def commit(point, previous, backtracks):
        nonlocal checkpoint, parent_hash
        _check_cancel(cancel_token)
        row = _record(point, merit, settings, previous, backtracks, len(history), evaluations, elapsed())
        history.append(row)
        checkpoint = _checkpoint(history, point, merit, policy, input_hash, parent_hash,
                                 restarts, evaluations, steps, max_evaluations)
        if on_accepted:
            on_accepted(deepcopy(_summary(row)), row["controls_mm"].copy(), deepcopy(checkpoint))
        parent_hash = checkpoint["checkpoint_sha256"]
        if progress:
            progress(deepcopy(row))
        stage("checkpoint")

    if resumed:
        current = cached = solve(np.asarray(resume_state["x"]), replay=True)
        _check_replay(resume_state, current, merit, settings)
        first = current if len(history) == 1 else _baseline(problem, history[0])
        checkpoint = _checkpoint(history, current, merit, policy, input_hash, parent_hash,
                                 restarts, evaluations, steps, max_evaluations)
        stage("checkpoint")
    else:
        first = current = cached = solve(problem.x0)
        merit = Merit.at_start(first, settings)
        commit(first, first, 0)

    def evaluate(x):
        nonlocal cached
        boundary()
        if not np.array_equal(x, cached.x):
            try:
                cached = solve(x)
            except study_protocol.NonsmoothError as exc:
                if exc.details["stage"] != "geometry":
                    raise
                # A trial on a DF kink has no gradient for the line search.
                accept(x, skip_first=True)
                raise _Restart
            boundary()
        return cached

    def cost(x):
        point = evaluate(x)
        return scale * merit.value(point), scale * merit.gradient(point)

    def improves(point):
        return (merit.feasible(point, settings) and merit.value(point) < merit.value(current)
                and point.values[0] > current.values[0])

    def accept(x, *, skip_first=False):
        nonlocal current, cached
        if np.array_equal(x, current.x):
            return
        for backtracks in range(int(skip_first), 9):
            boundary()
            trial_x = current.x + (x - current.x) * 0.5**backtracks if backtracks else x
            trial = cached if np.array_equal(trial_x, cached.x) else solve(trial_x, values_only=True)
            boundary()
            if branch_policy == "reject" and not np.array_equal(trial.geometry.branches, current.geometry.branches):
                continue
            if trial.jacobian is None and improves(trial):
                try:
                    trial = solve(trial.x)
                except study_protocol.NonsmoothError as exc:
                    if exc.details["stage"] != "geometry":
                        raise
                    continue
                boundary()
            if improves(trial):
                commit(trial, current, backtracks)
                current = cached = trial
                boundary()
                row = history[-1]
                if len(history) > steps or backtracks or row["df_crossings"] or row["snap_changes"]:
                    raise _Restart
                return
        if branch_policy == "reject":
            raise _Stop("no_feasible_ascent")
        raise _Restart

    constraints = ()
    if method == "SLSQP":
        constraints = (dict(type="ineq", fun=lambda x: -merit.constraints(evaluate(x)),
                            jac=lambda x: -evaluate(x).jacobian[1:] / merit.limits[:, None]),)
    termination = "step_budget"
    try:
        boundary()
        while len(history) <= steps:
            count = len(history)
            try:
                result = minimize(cost, current.x, method=method, jac=True, bounds=[(0.0, 1.0)] * scale,
                                  constraints=constraints, callback=accept,
                                  options=dict(maxiter=steps + 1 - count, ftol=1e-12))
            except _Restart:
                if len(history) == count:
                    termination = "no_feasible_ascent"
                    break
                continue
            if len(history) <= steps:
                termination = "no_feasible_ascent" if len(history) == 1 else str(result.message)
            break
    except _Stop as stop:
        termination = str(stop)
    _check_cancel(cancel_token)
    if evaluations != checkpoint["evaluations"]:
        checkpoint = _checkpoint(history, current, merit, policy, input_hash, parent_hash,
                                 restarts, evaluations, steps, max_evaluations)
    baseline = _with_controls(problem.config, first.controls)
    candidate = _with_controls(deepcopy(problem.config), current.controls) if len(history) > 1 else None
    return Optimization(settings, method, merit, first, current, history, termination, baseline, candidate,
                        evaluations, checkpoint, resumed)


def _resolve_extensions():
    solver_path = os.environ.get("TPMSHX_NATIVE_SOLVER_EXTENSION")
    extensions.require_adjoint_capability(solver_path)
    loaded = {
        "solver": extensions.load("solver", solver_path),
        "preparation": extensions.load("preparation"),
        "geometry": extensions.load("geometry"),
        "result": extensions.load("result"),
    }
    extensions.require_phase_capability(loaded["geometry"].path)
    extensions.require_desktop_hx_capability(
        preparation_path=loaded["preparation"].path,
        solver_path=loaded["solver"].path,
        result_path=loaded["result"].path,
    )
    return loaded


def _official_inputs(config):
    """Remove only the design and the speeds that preparation must resolve."""
    if (not config.is_3d or not config.flags.desktop_hx_v1 or config.geometry.delta_levelset != 0
            or not config.zones.enabled or config.zones.axis != "continuous"):
        raise ValueError("expected a continuous 3D desktop HX design at zero offset")
    frozen = config.to_dict()
    spec = frozen["zones"]["config"]
    spec.pop("x_decision")
    study_protocol.validate(spec, "FieldSpec", "task.field_spec")
    study_protocol._adjoint_grid(list(_grid(config)), spec)
    for label in "AB":
        fluid = frozen["fluid_" + label]
        if fluid["mass_flow_kg_s"] is not None:
            fluid.pop("u_mps")
    return frozen


def _official_metrics(report):
    metrics, flows = {}, {}
    for key, unit in (*_UNITS.items(), ("mass_flow_A", "kg/s"), ("mass_flow_B", "kg/s")):
        metric = report.metrics[key.replace("_adv", "")]
        if (metric.status != "available" or metric.spec.unit != unit
                or type(metric.value) not in (int, float) or not np.isfinite(metric.value)):
            raise RuntimeError(f"invalid official metric {key}")
        if key in _UNITS:
            metrics[key] = metric.value
        else:
            flows[key[-1]] = metric.value
    if min(flows.values()) <= 0:
        raise RuntimeError("invalid inlet mass flow")
    return metrics, flows


def _read_official(folder, config, case_id, result_id, report_id, point):
    """Check both archive links and reduce the saved fields again."""
    from tm1.file_io.case_io import load_case
    from tm1.file_io.metrics_io import load_metrics
    from tm1.file_io.result_io import load_result
    from tm1.postprocess.api import evaluate

    case = load_case(folder / "case.yaml")
    result = load_result(folder / "results.h5")
    report = load_metrics(folder / "metrics.json")
    if (case.case_id != case_id or result.case_id != case_id or result.result_id != result_id
            or report.source_result_id != result_id or report.result_id != report_id
            or report.qualification["source_result_id"] != result_id or result.run_status["converged"] is not True
            or case.parameters.get("desktop_hx_v1") is not True):
        raise RuntimeError("official desktop solve or archive identity failed")
    # load_case and load_result verify the desktop calibration seals.
    calibration = mutable_data(result.metadata["calibration_evidence"])
    if calibration["config_sha256"] != case.parameters["calibration_evidence"]["config_sha256"]:
        raise RuntimeError("official calibration changed")
    reduced = evaluate(result)
    qualification = mutable_data(report.qualification)
    if report.metrics != reduced.metrics or qualification != mutable_data(reduced.qualification):
        raise RuntimeError("official metrics or qualification changed")
    if (type(qualification["physical"]["passed"]) is not bool
            or qualification["design"]["status"] not in study_protocol.ADJOINT_CERTIFICATION_STATES["design"]):
        raise RuntimeError("invalid official qualification")
    metrics, flows = _official_metrics(report)
    expected = config.to_dict()
    speeds = {}
    for label in "AB":
        fluid = expected["fluid_" + label]
        speed = speeds[label] = case.parameters["u_" + label]
        if fluid["mass_flow_kg_s"] is not None:
            if not np.isclose(flows[label], fluid["mass_flow_kg_s"], rtol=1e-8, atol=0):
                raise RuntimeError("official mass flow changed")
            fluid["u_mps"] = speed
        if (fluid["u_mps"] != speed or result.metadata["parameters"]["u_" + label] != speed
                or not 0 < speed < np.inf):
            raise RuntimeError("official inlet speed changed")
    if mutable_data(case.config_snapshot) != expected:
        raise RuntimeError("official configuration changed")
    widths = tuple(case.grid["d" + axis] for axis in "xyz")
    shape = tuple(map(len, widths))
    if shape != _grid(config) or any(not np.array_equal(case.grid[k], result.grid[k]) for k in case.grid):
        raise RuntimeError("official grid changed")
    sampled = phase_bundle.field(expected).evaluate_volume(*shape, *widths)
    for i, name in enumerate(("sampled_L_mm", "sampled_t_mm")):
        if (not np.array_equal(sampled[i], case.design_fields[name])
                or not np.array_equal(sampled[i], result.metadata["design_fields"][name])
                or (point is not None and not np.array_equal(sampled[i], point.sampled_mm[i]))):
            raise RuntimeError("official sampling changed the design")
    controls = expected["zones"]["config"]["x_decision"]
    files = [phase_bundle.file_info(folder / name) for name in ("case.yaml", "case.h5", "results.h5", "metrics.json")]
    hashes = dict(config_sha256=phase_bundle.digest(expected), case_yaml_sha256=files[0]["sha256"],
                  case_payload_sha256=files[1]["sha256"], result_sha256=files[2]["sha256"],
                  metrics_sha256=files[3]["sha256"])
    return dict(config=expected, config_sha256=hashes["config_sha256"], case_id=case_id, result_id=result_id,
                control_sha256=phase_bundle.digest(controls), sampled_sha256=_sample_hash(sampled),
                actual_grid=list(shape), grid_sha256=_sample_hash(widths), files=files, source_hashes=hashes,
                metrics=metrics, units=_UNITS.copy(), inlet_mass_kg_s=flows, inlet_velocity_m_s=speeds,
                effectiveness=report.metrics["effectiveness"].value, qualification=qualification,
                calibration_evidence=calibration, sampled_ranges_mm=[phase_bundle.limits(a) for a in sampled])


@dataclass(frozen=True)
class _OfficialRequest:
    config: ComputeConfig
    smoothness: dict | None
    cancel: object
    progress: object
    cpu_threads: int


def _official(request, point, folder, *, solver_path):
    from tm1.compute import compute
    from tm1.file_io.case_io import save_case
    from tm1.file_io.metrics_io import save_metrics
    from tm1.file_io.result_io import save_result
    from tm1.run_control.module_ports import RunControl

    config = request.config.validate()
    spec = dict(config.zones.config)
    controls = spec.pop("x_decision")
    if point is not None and not np.array_equal(controls, point.controls.ravel()):
        raise RuntimeError("official controls changed")
    validation = None
    if request.smoothness is not None:
        validation = field_smoothness.validate_decision(controls, spec, _domain(config), request.smoothness)
    control = RunControl(native_library=str(solver_path), cpu_threads=request.cpu_threads,
                         cancel_check=None if request.cancel is None else lambda: _cancelled(request.cancel))
    case, result, report = compute(config, control=control, progress_cb=request.progress)
    control.check_cancelled()
    with TemporaryDirectory(dir=folder.parent, prefix=".official-") as tmp:
        stage = Path(tmp) / "archive"
        stage.mkdir()
        save_case(case, stage / "case.yaml")
        save_result(result, stage / "results.h5")
        save_metrics(report, stage / "metrics.json")
        control.check_cancelled()
        row = _read_official(stage, config, case.case_id, result.result_id, report.result_id, point)
        control.check_cancelled()
        stage.rename(folder)
        return dict(row, smoothness=validation)


def _pressure_factors(values):
    factors = list(values)
    study_protocol.validate(factors, "Range", "pressure_factor")
    if min(factors) < 1:
        raise ValueError("invalid official pressure factors")
    return factors


def _comparison(baseline, candidate, factors):
    first, last = baseline["metrics"], candidate["metrics"]
    for metrics in (first, last):
        if not all(type(metrics[k]) in (int, float) and np.isfinite(metrics[k]) for k in _UNITS):
            raise ValueError("invalid official comparison metrics")
    if min(first[k] for k in OBJECTIVES) <= 0:
        raise ValueError("positive official baseline required")
    limits = {k: first[k] * f for k, f in zip(OBJECTIVES[1:], factors, strict=True)}
    if not np.isfinite(list(limits.values())).all():
        raise ValueError("invalid official pressure limits")
    margins = {k: cap - last[k] for k, cap in limits.items()}
    delta = {k: last[k] - first[k] for k in _UNITS}
    flow_delta = {
        k: v - baseline["inlet_mass_kg_s"][k] for k, v in candidate.get("inlet_mass_kg_s", {}).items()
    }
    status = ("constraint_failed" if min(margins.values()) < 0 else
              "improved" if delta["Q_adv_A"] > 0 else "no_gain")
    return dict(status=status, pressure_factor=factors, limits_Pa=limits, margin_Pa=margins,
                improvement_W=delta["Q_adv_A"], difference=delta, inlet_mass_change_kg_s=flow_delta,
                relative={k: delta[k] / abs(first[k]) if first[k] else None for k in _UNITS})


def adjoint_certification(baseline, candidate, *, pressure_factor=(1., 1.), qc="not_run"):
    """Combine verified official records and a separate verified QC verdict.

    handoff_if_qc_passes describes the qualification decision. A not_run
    verdict keeps the actual export gate closed. This never grants consent.
    """
    factors = _pressure_factors(pressure_factor)
    records = {"baseline": baseline, "candidate": candidate}
    complete = all(row is not None for row in records.values())
    comparison = (_comparison(baseline, candidate, factors) if complete else dict(status="unavailable"))
    physical, design, calibration, reasons = {}, {}, {}, []
    for role, row in records.items():
        qualification = (row or {}).get("qualification", {})
        physical[role] = qualification.get("physical", {})
        design[role] = qualification.get("design", {})
        calibration[role] = (row or {}).get("calibration_evidence", {}).get("overall", {})
    physics = ("failed" if any(v.get("passed") is False or v.get("status") == "failed" for v in physical.values())
               else "passed" if all(v.get("passed") is True and v.get("status", "passed") == "passed"
                                    for v in physical.values()) else "unverified")
    status = "eligible"
    for role, gate in design.items():
        why = gate.get("reasons")
        if (gate.get("status") == "rejected" and gate.get("eligible") is False
                and isinstance(why, list) and why and all(isinstance(r, str) and r.strip() for r in why)):
            reasons.extend(why)
            if status == "eligible":
                status = "rejected"
        elif not (gate.get("status") == "eligible" and gate.get("eligible") is True and why == []):
            status = "unverified"
    calibrated = all(
        v.get("status") in ("measured", "extrapolated")
        and isinstance(v.get("evidence_sha256"), str) and len(v["evidence_sha256"]) == 64
        and all(c in "0123456789abcdef" for c in v["evidence_sha256"])
        and (v["status"] != "extrapolated" or design[role].get("eligible") is False)
        for role, v in calibration.items()
    )
    path = "disabled"
    if comparison["status"] == "improved" and physics == "passed" and calibrated:
        path = {"eligible": "ready", "rejected": "research_only"}.get(status, "disabled")
    states = dict(recompute="passed" if complete else "failed", comparison=comparison["status"],
                  physical=physics, design=status, qc=qc, handoff=path if qc in ("pass", "warn") else "disabled")
    study_protocol.validate(states, "AdjointStates", "certification.states")
    return dict(states=states, comparison=comparison, handoff_if_qc_passes=path, calibration_verified=calibrated,
                design=dict(status=status, eligible=status == "eligible", reasons=list(dict.fromkeys(reasons))),
                watermark="research_unqualified" if status == "rejected" else None,
                physical=physical, design_by_role=design, calibration=calibration,
                evidence_sha256={k: (v or {}).get("row_sha256") for k, v in records.items()})


def official_recompute(baseline_config, candidate_config, output_root, *, cancel=None, progress_cb=None,
                       pressure_factor=(1., 1.), source_step=1, smoothness=None, cpu_threads=1,
                       points=(None, None)):
    """Solve both filtered configurations. Leave QC and publication to the caller.

    Supply an empty destination or a private staging directory. progress_cb
    receives a stage and a percentage in a dictionary. Pass the two optional
    surrogate points for a bitwise check against the accepted samples.
    """
    _check_cancel(cancel)
    if cancel is not None and not callable(cancel) and not hasattr(cancel, "is_set"):
        raise TypeError("official cancellation requires a callback, Event or DesignCancel")
    factors = _pressure_factors(pressure_factor)
    if candidate_config is None:
        cert = adjoint_certification(None, None, pressure_factor=factors)
        return dict(baseline=None, candidate=None, termination="no_feasible_ascent",
                    comparison=cert["comparison"], certification=cert)
    configs = deepcopy((baseline_config, candidate_config))
    if (_official_inputs(configs[0]) != _official_inputs(configs[1])
            or type(source_step) is not int or source_step < 1):
        raise ValueError("official designs must share the frozen baseline")
    solver = extensions.load("solver", os.environ.get("TPMSHX_NATIVE_SOLVER_EXTENSION"))
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    if any((root / role).exists() for role in ("baseline", "candidate")):
        raise FileExistsError("official archive already exists")
    rows = {}
    for i, (role, config, point) in enumerate(zip(("baseline", "candidate"), configs, points, strict=True)):
        def notify(percent, name=role):
            _check_cancel(cancel)
            if progress_cb:
                progress_cb(dict(stage="official_" + name, percent=percent))
                _check_cancel(cancel)

        notify(0)
        request = _OfficialRequest(config, smoothness, cancel, lambda percent: notify(min(99, percent)), cpu_threads)
        row = _official(request, point, root / role, solver_path=solver.path)
        row.update(role=role, index=i, source="official", source_step=source_step if i else 0,
                   solver_sha256=solver.sha256, condition_id="base", grid="coarse", variant="field")
        row["row_sha256"] = phase_bundle.digest(row)
        rows[role] = row
        notify(100)
    if rows["baseline"].get("grid_sha256") != rows["candidate"].get("grid_sha256"):
        raise RuntimeError("official grids differ")
    cert = adjoint_certification(**rows, pressure_factor=factors)
    return dict(**rows, comparison=cert["comparison"], certification=cert)


def _quality(config, sample):
    from tm1.physical_models.tpms_phase import check_refinement, from_control_field
    from tm1.postprocess.lattice_qc import quality_check

    field = phase_bundle.field(config)
    plan = from_control_field(field, sample["counts"], delta=config["geometry"]["delta_levelset"], workers=1)
    ports = phase_bundle.ports(config, list(plan.domain_mm))
    qc = quality_check(plan, ports=ports, min_wall_mm=sample["min_wall_mm"],
                       refinement=check_refinement(plan, field),
                       calibrated=phase_bundle.tpms(config, field)["geometry_model"] != "co2")
    if not phase_bundle._certified(qc):
        raise RuntimeError(("full-voxel QC rejected", qc["failures"], qc["unresolved"]))
    return qc


def _software(loaded):
    from tm1._version import __version__
    from tm1.applications.optimization import adjoint_surrogate
    from tm1.solvers import adjoint

    sources = [Path(path) for path in (__file__, adjoint_surrogate.__file__, adjoint.__file__, phase_bundle.__file__)]
    return dict(tm1=__version__, python=platform.python_version(), numpy=np.__version__, scipy=scipy.__version__,
                desktop_resources_sha256=resources_sha256(),
                sources={p.name: sha256(p.read_bytes()).hexdigest() for p in sources},
                extensions={name: loaded[name].sha256
                            for name in ("solver", "preparation", "geometry", "result")})


def _write_manifest(path, manifest):
    payload = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    with path.open("wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    verified = json.loads(path.read_text(encoding="utf-8"))
    if (
        verified.get("software_digests") != manifest["software_digests"]
        or verified.get("bundle_receipt") != manifest["bundle_receipt"]
        or verified.get("certification") != manifest["certification"]
    ):
        raise RuntimeError("manifest readback mismatch")


def _stage_paths(root: Path, token: str) -> tuple[Path, Path, Path]:
    base = f".{root.name}.staging-{token}"
    return root.parent / base, root.parent / f"{base}.json", root.parent / f"{base}.lock"


def _write_json_durable(path: Path, data: dict) -> None:
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    with path.open("wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _reclaim_abandoned_stages(root: Path) -> None:
    """Remove abandoned staging directories owned by earlier dead runs for the same target."""
    from tm1.file_io.output_lock import LockBusy, hold_lock

    parent = root.parent
    if not parent.is_dir():
        return
    prefix = f".{root.name}.staging-"
    for entry in list(parent.iterdir()):
        name = entry.name
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        token = name[len(prefix) : -len(".json")]
        if len(token) != 32 or not all(c in "0123456789abcdef" for c in token):
            continue
        stage, marker, lock = _stage_paths(root, token)
        try:
            if marker.is_symlink() or not marker.is_file():
                continue
            if lock.is_symlink() or not lock.is_file():
                continue
            cleared = False
            with hold_lock(lock):
                if marker.is_symlink() or not marker.is_file():
                    continue
                meta = json.loads(marker.read_text(encoding="utf-8"))
                if (
                    not isinstance(meta, dict)
                    or meta.get("format") != _STAGE_FORMAT
                    or meta.get("target_name") != root.name
                    or meta.get("stage_name") != stage.name
                    or type(meta.get("stage_dev")) is not int
                    or type(meta.get("stage_ino")) is not int
                ):
                    continue
                try:
                    info = os.lstat(stage)
                except FileNotFoundError:
                    marker.unlink(missing_ok=True)
                    cleared = not marker.exists()
                else:
                    if (
                        stage.is_symlink()
                        or not stage.is_dir()
                        or info.st_dev != meta["stage_dev"]
                        or info.st_ino != meta["stage_ino"]
                    ):
                        continue
                    shutil.rmtree(stage)
                    if not stage.exists():
                        marker.unlink(missing_ok=True)
                        cleared = not marker.exists()
            if cleared:
                lock.unlink(missing_ok=True)
        except (LockBusy, OSError, ValueError):
            continue


def _offline_phase_plan(candidate, directory, sample, certification, software, policy, settings):
    cfg = candidate["config"]
    field = phase_bundle.field(cfg)
    hashes = dict(candidate["source_hashes"])
    archive = dict(directory=directory, case_dir=directory, case_id=candidate["case_id"],
                   result_id=candidate["result_id"])
    stamp = phase_bundle._archived_result(cfg, field, archive, hashes)
    stamp.update(source_kind="adjoint", role="candidate", source_step=candidate["source_step"],
                 source_sha256=candidate["row_sha256"], config_sha256=hashes["config_sha256"], warnings_zh=[])
    hashes.update(row_sha256=candidate["row_sha256"], sampled_sha256=candidate["sampled_sha256"],
                  control_sha256=candidate["control_sha256"], smoothness=settings.limits,
                  smoothness_check=candidate["smoothness"], solver_policy=policy)
    plan = phase_bundle.build_phase_plan(
        cfg, field, *phase_bundle.domain(cfg, None), sample, stamp, study_protocol.ADJOINT_REPORT_FORMAT,
        dict(original=dict(kind="adjoint", field_spec=settings.spec), software=software), hashes,
    )
    return phase_bundle.bind_adjoint_certification(plan, certification)


def certify_adjoint_design(optimization, output, *, accept_research_warnings=False, research_handoff=False,
                           research_acknowledgment_sha256=None):
    """Replay both designs before any offline handoff.

    A rejected design defaults to a report only. To request the offline package, set research_handoff
    and supply a digest or a callback that obtains the user's digest from the sealed preview.
    Geometric warning acceptance is separate.
    """
    from tm1.applications.ntop.bridge import verify_sealed_v2_bundle
    from tm1.file_io.output_lock import hold_lock

    loaded = _resolve_extensions()
    settings, best = optimization.settings, optimization.best
    if not optimization.merit.feasible(best, settings) or best.values[0] <= optimization.first.values[0]:
        raise ValueError("no feasible surrogate improvement")
    root = Path(output)
    _reclaim_abandoned_stages(root)
    if root.exists():
        raise FileExistsError(str(root))
    root.parent.mkdir(parents=True, exist_ok=True)
    stage, marker, lock = _stage_paths(root, uuid4().hex)
    committed = False
    cleared = False
    try:
        with hold_lock(lock):
            stage.mkdir(exist_ok=False)
            info = os.lstat(stage)
            _write_json_durable(
                marker,
                dict(
                    format=_STAGE_FORMAT,
                    target_name=root.name,
                    stage_name=stage.name,
                    stage_dev=int(info.st_dev),
                    stage_ino=int(info.st_ino),
                    pid=os.getpid(),
                ),
            )
            frozen = getattr(optimization, "baseline_config", None)
            if frozen is None:
                frozen = compute_config(settings, np.repeat(settings.initial_mm, best.x.size // 2))
            policy = getattr(optimization, "checkpoint", {}).get("solver_policy", dict(
                second_order_upwind=False, primal_tol=1e-12, cpu_threads=1, controlled_benchmark=False))
            replay = official_recompute(
                _with_controls(frozen, optimization.first.controls), _with_controls(frozen, best.controls), stage,
                pressure_factor=settings.pressure_factor, source_step=max(1, len(optimization.history) - 1),
                smoothness=settings.limits, points=(optimization.first, best), cpu_threads=policy["cpu_threads"],
            )
            official = {role: replay[role] for role in ("baseline", "candidate")}
            base, final = (official[k]["metrics"] for k in ("baseline", "candidate"))
            comparison = replay["comparison"]
            caps = comparison["limits_Pa"]
            if replay["certification"]["states"]["physical"] == "failed":
                raise RuntimeError("official desktop solve failed")
            if comparison["status"] != "improved":
                raise RuntimeError(("official improvement or pressure constraint failed", base, final, caps))

            sample = dict(route="phase_v2", sampling="boundaries", counts=[33, 17, 17], min_wall_mm=settings.t_min)
            baseline_qc = _quality(official["baseline"]["config"], sample)
            candidate = official["candidate"]
            qc = _quality(candidate["config"], sample)
            certification = adjoint_certification(**official, pressure_factor=settings.pressure_factor,
                                                  qc=qc.get("state", "unresolved"))
            software = _software(loaded)
            handoff = certification["states"]["handoff"]
            receipt = None
            reason = None
            preview = dict(warning_sha256=None, warnings_zh=[])
            ack = research_acknowledgment_sha256
            if handoff != "research_only" and (research_handoff is not False or ack is not None):
                raise phase_bundle.BundleError("invalid", "research_handoff")
            if handoff == "disabled":
                reason = "handoff_disabled"
            else:
                plan = _offline_phase_plan(candidate, stage / "candidate", sample, certification,
                                           software, policy, settings)
                preview = plan.preview
                if (not preview["export_allowed"] or preview["stamp"]["integrity"] != "result_verified"
                        or preview["qc"] != qc):
                    raise RuntimeError(("archive QC did not reproduce the certificate", preview["qc"]["unresolved"]))
                if handoff == "research_only" and research_handoff is False and ack is None:
                    reason = "research_ack_required"
                else:
                    if preview["warnings_zh"] and accept_research_warnings is not True:
                        raise RuntimeError(("offline research warning acceptance required", preview["warnings_zh"]))
                    if research_handoff is True and callable(ack):
                        ack = ack(deepcopy(preview))
                    bundle = stage / "phase_v2"
                    receipt = phase_bundle.write_phase_bundle(
                        plan, bundle, confirmed_warning_sha256=preview["warning_sha256"],
                        research_handoff=research_handoff, research_acknowledgment_sha256=ack,
                    )
                    files = phase_bundle.verify_phase_bundle(bundle, plan=plan, expected_files=receipt["files"])
                    sealed = verify_sealed_v2_bundle(bundle, expected_provenance_sha256=receipt["provenance_sha256"])
                    if len(files) != 14 or sealed["mapping"]["plan_sha256"] != receipt["plan_sha256"]:
                        raise RuntimeError("invalid Route 2 receipt")

            discrepancy = {}
            for name, point in (("baseline", optimization.first), ("candidate", best)):
                discrepancy[name] = {
                    key: dict(surrogate=point.metrics[key], official=value, difference=point.metrics[key] - value,
                              relative=(point.metrics[key] - value) / abs(value) if value else None)
                    for key, value in official[name]["metrics"].items()
                }
            merit = optimization.merit
            manifest = dict(
                settings=asdict(settings), config=candidate["config"], controls=best.controls.tolist(),
                method=optimization.method, termination=optimization.termination, history=optimization.history,
                merit=_merit_state(merit), certification=certification, comparison=comparison,
                adjoint=policy,
                coarea=coarea_audit(settings.topology), official=official, official_limits_Pa=caps,
                official_margin_Pa=comparison["margin_Pa"],
                improvement_W=comparison["improvement_W"], surrogate_vs_official=discrepancy,
                sample=sample, baseline_qc=baseline_qc, qc=qc, bundle_receipt=receipt,
                warning_sha256=preview["warning_sha256"], warnings_zh=preview["warnings_zh"],
                bundle_reason=reason, plan_sha256=preview.get("plan_sha256"), research_handoff=research_handoff,
                research_acknowledgment_sha256=ack, disclaimer_zh=preview.get("disclaimer_zh"),
                research_warning_acceptance=accept_research_warnings, software_digests=software,
            )
            _write_manifest(stage / "manifest.json", manifest)
            _reclaim_abandoned_stages(root)
            stage.rename(root)
            committed = True
            if not stage.exists():
                try:
                    marker.unlink(missing_ok=True)
                    cleared = not marker.exists()
                except OSError:
                    cleared = False
        if cleared:
            try:
                lock.unlink(missing_ok=True)
            except OSError:
                pass
        return manifest
    except BaseException:
        if not committed:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
            if not stage.exists():
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass
                if not marker.exists():
                    try:
                        lock.unlink(missing_ok=True)
                    except OSError:
                        pass
        raise


def _confirm_research(preview):
    print(preview["disclaimer_zh"], preview["design"]["reasons"], flush=True)
    print("Research acknowledgment SHA-256:", preview["research_acknowledgment_sha256"], flush=True)
    return input("Enter the research digest to confirm this offline handoff: ").strip()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Optimize and certify a local 3D air/water research design.",
        epilog="For a rejected design, the default output contains only the archives and the report. "
               "To export a marked offline bundle, use --research-handoff and confirm the separate digest.",
    )
    parser.add_argument("--output", type=Path, required=True, help="New directory for the archives, report and any authorized bundle")
    parser.add_argument("--steps", type=int, default=3, help="Maximum accepted iterations")
    parser.add_argument("--accept-research-warnings", action="store_true",
                        help="Accept recorded geometric warnings for offline research export only")
    parser.add_argument("--research-handoff", action="store_true",
                        help="Prompt for the independent digest of a rejected design. Offline use only.")
    args = parser.parse_args(argv)
    _reclaim_abandoned_stages(args.output)
    if args.output.exists() or args.steps < 1:
        parser.error("use a new output directory and a positive step budget")
    _resolve_extensions()
    run = optimize_design(steps=args.steps, progress=lambda row: print(row["metrics"], flush=True))
    manifest = certify_adjoint_design(
        run, args.output, accept_research_warnings=args.accept_research_warnings,
        research_handoff=args.research_handoff,
        research_acknowledgment_sha256=_confirm_research if args.research_handoff else None,
    )
    print(json.dumps(dict(manifest=str(args.output / "manifest.json"), improvement_W=manifest["improvement_W"],
                          bundle_reason=manifest["bundle_reason"], warnings=manifest["warnings_zh"]), ensure_ascii=False))


if __name__ == "__main__":
    main()
