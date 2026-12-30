"""Optimize a continuous desktop heat exchanger with the research adjoint.

Run python -m tm1.applications.optimization.adjoint_design --help for the
offline benchmark. The surrogate never produces a solver result archive.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
from uuid import uuid4

import numpy as np
import scipy
from scipy.optimize import minimize, nnls

from tm1.applications.optimization import field_smoothness, phase_bundle
from tm1.applications.optimization.adjoint_surrogate import (
    Geometry, HelmholtzFilter, TensorLinear, coarea_audit, geometry_surrogate_v1,
)
from tm1.cpp_interface import extensions
from tm1.data_types.compute_config import (
    ComputeConfig, FluidConfig, GeometryConfig, PartialBCConfig, SolverConfig, ZoneInputConfig,
)
from tm1.data_types.portable_data import mutable_data
from tm1.model_configs.df_domain import TRAIN_L, TRAIN_T
from tm1.preprocess.desktop_hx import desktop_config, resources_sha256
from tm1.solvers.adjoint import METRICS, prepare_adjoint

OBJECTIVES = ("Q_adv_A", "dP_A", "dP_B")
DOMAIN_M = (0.060, 0.030, 0.030)
_STAGE_FORMAT = "tm1.adjoint-stage/2"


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
    max_grad_L: float = 0.035
    max_grad_t: float = 0.005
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
        return dict(kind=field_smoothness.KIND, max_grad_L=self.max_grad_L, max_grad_t=self.max_grad_t)

    def __post_init__(self):
        if (len(self.shape) != 3 or len(self.grid) != 3 or
                any(type(n) is not int or n < 2 for n in (*self.grid, *self.shape))):
            raise ValueError("expected a volume and a three-dimensional control grid")
        for x, (lo, hi), domain in zip(self.initial_mm, self.bounds, (TRAIN_L, TRAIN_T), strict=True):
            if not domain[0] <= lo < x < hi <= domain[1]:
                raise ValueError("expected an interior uniform start in the DF domain")
        if (not np.isfinite(self.t_min) or self.t_min <= 0 or not np.isfinite(self.penalty)
                or self.penalty <= 0 or not np.isfinite(self.smooth_weight) or self.smooth_weight < 0
                or len(self.pressure_factor) != 2 or not all(1 <= v < np.inf for v in self.pressure_factor)):
            raise ValueError("invalid thickness, pressure limits or penalty")
        field_smoothness.normalize_smoothness(self.limits)


def compute_config(settings, controls):
    """Keep the nominal reference cell fixed. Only x_decision varies."""
    nx, ny, nz = settings.grid
    lx, ly, lz = DOMAIN_M
    return desktop_config(ComputeConfig(
        geometry=GeometryConfig(tpms=settings.topology, L_dom_m=lx, H_dom_m=ly, Lz_m=lz, delta_levelset=0.0),
        solver=SolverConfig(Nx=nx, Ny=ny, Nz=nz, max_iter_simple=5000),
        fluid_A=FluidConfig(type="air", u_mps=8.0, T_in_K=350.0, P_in_Pa=2e5),
        fluid_B=FluidConfig(type="water", u_mps=0.1, T_in_K=320.0, P_in_Pa=2e6),
        bc_A=PartialBCConfig(dir=0, in_ctr=ly/2, in_w=ly, out_ctr=ly/2, out_w=ly),
        bc_B=PartialBCConfig(dir=3, in_ctr=lx/2, in_w=lx, out_ctr=lx/2, out_w=lx),
        zones=ZoneInputConfig(enabled=True, axis="continuous",
                              config=dict(settings.spec, x_decision=np.asarray(controls).ravel().tolist())),
    ))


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

    def __init__(self, settings=Settings()):
        self.settings = settings
        self.filters = [HelmholtzFilter(settings.shape, DOMAIN_M, r) for r in (settings.r_L, settings.r_t)]
        self.lo, hi = field_smoothness.bounds(settings.spec)
        self.span = hi - self.lo
        uniform = np.repeat(settings.initial_mm, self.lo.size // 2)
        self.x0 = (uniform - self.lo) / self.span
        self.config = compute_config(settings, uniform)
        self.case = prepare_adjoint(self.config, second_order_upwind=False, primal_tol=1e-12, cpu_threads=1)
        self.sampler = TensorLinear(settings.shape, DOMAIN_M, self.case.prepared["widths"])

    def filtered(self, x):
        x = np.asarray(x, dtype=float)
        if x.shape != self.x0.shape or not np.all((x >= 0) & (x <= 1)):
            raise ValueError("expected normalized controls in [0, 1]")
        raw = (self.lo + self.span * x).reshape(2, *self.settings.shape)
        return np.stack([f.apply(row) for f, row in zip(self.filters, raw, strict=True)])

    def _pullback(self, control_grad):
        return self.span * np.stack([f.transpose(g) for f, g in zip(self.filters, control_grad, strict=True)]).ravel()

    def _smoothness(self, controls):
        """Penalize mean squared edge slopes relative to the gradient limits."""
        smooth = 0.0
        gradient = np.zeros_like(controls)
        for row, g, limit in zip(controls, gradient, (self.settings.max_grad_L, self.settings.max_grad_t), strict=True):
            for axis, length in enumerate(DOMAIN_M):
                scale = (row.shape[axis] - 1) / (1000 * length * limit)
                diff = np.diff(row, axis=axis) * scale
                smooth += np.mean(diff**2)
                delta = (2 * scale / diff.size) * np.moveaxis(diff, axis, 0)
                target = np.moveaxis(g, axis, 0)
                target[1:] += delta
                target[:-1] -= delta
        return float(smooth * self.settings.smooth_weight), self._pullback(gradient * self.settings.smooth_weight)

    def evaluate(self, x, *, values_only=False):
        ctrl = self.filtered(x)
        cfg = self.config.to_dict()
        cfg["zones"]["config"]["x_decision"] = ctrl.ravel().tolist()
        field = phase_bundle.field(cfg)
        maxima = tuple(field_smoothness.gradient_certificate(field, k)[0] for k in ("L", "t"))
        sampled = [self.sampler.apply(a, b) for a, b in zip(ctrl, self.settings.bounds, strict=True)]
        sampled_mm = tuple(pair[0] for pair in sampled)
        geometry = geometry_surrogate_v1(self.settings.topology, *sampled_mm,
                                         fluids=(self.config.fluid_A.type, self.config.fluid_B.type),
                                         k_s=self.config.geometry.k_s_W_mK)
        result = self.case.solve(OBJECTIVES, surrogate_fields=geometry.fields, values_only=values_only)
        diag = result["diagnostics"]
        if result["status"] != "ok" or result["source"] != "geometry_surrogate_v1":
            raise RuntimeError((result["status"], result["reason"], diag))
        if diag["replay_defect"] > 1e-10 or (not values_only and diag["linear_residual"] > 1e-10):
            raise RuntimeError("adjoint residual gate failed")
        jacobian = None
        if not values_only:
            rows = []
            for key in OBJECTIVES:
                # The reference scalars do not depend on the continuous controls.
                g = geometry.vjp(result["gradients"][key], partial_reference=result["partial_reference"][key])
                rows.append(self._pullback([self.sampler.transpose(a, mask)
                                            for a, (_, mask) in zip(g, sampled, strict=True)]))
            jacobian = np.stack(rows)
        metrics = {name: result["values"][name] for name in METRICS[:6]}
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
        return (bool(np.all(self.constraints(point) <= 0.0)) and point.max_grad[0] <= settings.max_grad_L
                and point.max_grad[1] <= settings.max_grad_t)


@dataclass
class Optimization:
    settings: Settings
    method: str
    merit: Merit
    first: Evaluation
    best: Evaluation
    history: list
    termination: str


def _record(point, merit, settings, previous, backtracks):
    branches = abs(point.geometry.branches - previous.geometry.branches)
    return dict(metrics=point.metrics, merit=merit.value(point), heat_objective=-point.values[0] / merit.Q_ref,
                feasible=merit.feasible(point, settings), pressure_residuals=merit.constraints(point).tolist(),
                penalties=dict(smooth=point.smooth, pressure=merit.value(point) + point.values[0] / merit.Q_ref
                               - point.smooth),
                max_grad_L=point.max_grad[0], max_grad_t=point.max_grad[1],
                df_patches=point.geometry.df_patches(), node_distance_mm=point.geometry.node_distance_mm,
                df_crossings=int(branches[:2].sum()),
                snap_changes=int(branches[2:].sum()), backtracks=backtracks, diagnostics=point.diagnostics,
                controls_mm=point.controls.ravel().tolist(), x=point.x.tolist())


class _Restart(Exception):
    """Leave the solver before it updates its Hessian with a rejected step."""


def optimize_design(settings=Settings(), *, method="L-BFGS-B", steps=3, progress=None):
    """Keep the full accepted trajectory. Stop if no feasible ascent step remains."""
    if method not in ("L-BFGS-B", "SLSQP") or type(steps) is not int or steps < 1:
        raise ValueError("expected L-BFGS-B or SLSQP and a positive step budget")
    problem = DesignProblem(settings)
    if method == "SLSQP" and problem.x0.size > 256:
        raise ValueError("SLSQP is for small comparisons only")
    first = current = cached = problem.evaluate(problem.x0)
    merit = Merit.at_start(first, settings)
    history = [_record(first, merit, settings, first, 0)]
    if progress:
        progress(history[-1])
    scale = first.x.size

    def evaluate(x):
        nonlocal cached
        if not np.array_equal(x, cached.x):
            cached = problem.evaluate(x)
        return cached

    def cost(x):
        point = evaluate(x)
        return scale * merit.value(point), scale * merit.gradient(point)

    def improves(point):
        return (merit.feasible(point, settings) and merit.value(point) < merit.value(current)
                and point.values[0] > current.values[0])

    def accept(x):
        nonlocal current, cached
        trial = evaluate(x)
        if np.array_equal(x, current.x):
            return
        for backtracks in range(9):
            if trial.jacobian is None and improves(trial):
                trial = evaluate(trial.x)
            if improves(trial):
                row = _record(trial, merit, settings, current, backtracks)
                history.append(row)
                current = cached = trial
                if progress:
                    progress(row)
                if len(history) > steps or backtracks or row["df_crossings"] or row["snap_changes"]:
                    raise _Restart
                return
            if backtracks < 8:
                trial = problem.evaluate(current.x + (x - current.x) * 0.5**(backtracks + 1), values_only=True)
        raise _Restart

    constraints = ()
    if method == "SLSQP":
        constraints = (dict(type="ineq", fun=lambda x: -merit.constraints(evaluate(x)),
                            jac=lambda x: -evaluate(x).jacobian[1:] / merit.limits[:, None]),)
    termination = "step_budget"
    while len(history) <= steps:
        count = len(history)
        try:
            result = minimize(cost, current.x, method=method, jac=True, bounds=[(0.0, 1.0)] * first.x.size,
                              constraints=constraints, callback=accept,
                              options=dict(maxiter=steps + 1 - count, ftol=1e-12))
        except _Restart:
            if len(history) == count:
                termination = "no_feasible_ascent"
                break
            continue
        if len(history) <= steps:
            termination = str(result.message)
        break
    return Optimization(settings, method, merit, first, current, history, termination)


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


def _official(settings, point, folder, *, solver_path):
    from tm1.compute import compute
    from tm1.file_io.case_io import save_case
    from tm1.file_io.metrics_io import save_metrics
    from tm1.file_io.result_io import save_result
    from tm1.run_control.module_ports import RunControl

    cfg = compute_config(settings, point.controls)
    validation = field_smoothness.validate_decision(point.controls.ravel(), settings.spec, DOMAIN_M, settings.limits)
    control = RunControl(native_library=str(solver_path), cpu_threads=1)
    case, result, report = compute(cfg, control=control)
    if (not case.parameters["desktop_hx_v1"] or not result.run_status["converged"]
            or not report.qualification["physical"]["passed"]):
        raise RuntimeError("official desktop solve failed")
    for name, array in zip(("L", "t"), point.sampled_mm, strict=True):
        if not np.array_equal(array, case.design_fields["sampled_" + name + "_mm"]):
            raise RuntimeError("official sampling changed the design")
    metrics = {name: report.metrics[name.replace("_adv", "")].value for name in METRICS[:6]}
    if not np.all(np.isfinite(list(metrics.values()))):
        raise RuntimeError("invalid official metrics")
    folder.mkdir()
    save_case(case, folder / "case.yaml")
    save_result(result, folder / "results.h5")
    save_metrics(report, folder / "metrics.json")
    hashes = dict(config_sha256=phase_bundle.digest(cfg.to_dict()),
                  result_sha256=phase_bundle.file_info(folder / "results.h5")["sha256"],
                  metrics_sha256=phase_bundle.file_info(folder / "metrics.json")["sha256"])
    return dict(config=cfg.to_dict(), case_id=case.case_id, result_id=result.result_id, metrics=metrics,
                smoothness=validation, source_hashes=hashes, calibration_evidence=mutable_data(
                    result.metadata["calibration_evidence"]), qualification=mutable_data(report.qualification),
                inlet_mass_kg_s={side: report.metrics["mass_flow_" + side].value for side in "AB"},
                effectiveness=report.metrics["effectiveness"].value,
                sampled_ranges_mm=[phase_bundle.limits(a) for a in point.sampled_mm])


def _quality(config, sample):
    from tm1.physical_models.tpms_phase import check_refinement, from_control_field
    from tm1.postprocess.lattice_qc import quality_check

    field = phase_bundle.field(config)
    plan = from_control_field(field, sample["counts"], delta=config["geometry"]["delta_levelset"], workers=1)
    ports = phase_bundle.ports(config, list(plan.domain_mm))
    qc = quality_check(plan, ports=ports, min_wall_mm=sample["min_wall_mm"],
                       refinement=check_refinement(plan, field))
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
        or verified.get("bundle_receipt", {}).get("provenance_sha256")
        != manifest["bundle_receipt"]["provenance_sha256"]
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


def certify_adjoint_design(optimization, output, *, accept_research_warnings=False):
    """Replay both designs, check the continuous solids and verify an offline Route 2 handoff.

    Warning acceptance here applies only to this local research package.
    It does not authorize a build, manufacture or a workstation transfer.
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
            solver_path = loaded["solver"].path
            official = {
                name: _official(settings, point, stage / name, solver_path=solver_path)
                for name, point in (("baseline", optimization.first), ("candidate", best))
            }
            base, final = (official[k]["metrics"] for k in ("baseline", "candidate"))
            caps = {k: base[k] * factor for k, factor in zip(OBJECTIVES[1:], settings.pressure_factor, strict=True)}
            if final["Q_adv_A"] <= base["Q_adv_A"] or any(final[k] > cap for k, cap in caps.items()):
                raise RuntimeError(("official improvement or pressure constraint failed", base, final, caps))

            sample = dict(route="phase_v2", sampling="boundaries", counts=[33, 17, 17], min_wall_mm=settings.t_min)
            baseline_qc = _quality(official["baseline"]["config"], sample)
            candidate = official["candidate"]
            qc = _quality(candidate["config"], sample)
            directory = stage / "candidate"
            archive = dict(directory=directory, case_dir=directory, case_id=candidate["case_id"],
                           result_id=candidate["result_id"])
            plan = phase_bundle.build_standalone_phase_plan(
                candidate["config"], sample=sample, source_kind="run", source_hashes=candidate["source_hashes"],
                accepted=dict(archive=archive), workers=1,
            )
            preview = plan.preview
            if (not preview["export_allowed"] or preview["stamp"]["integrity"] != "result_verified"
                    or preview["qc"] != qc):
                raise RuntimeError(("archive QC did not reproduce the certificate", preview["qc"]["unresolved"]))
            if preview["warnings_zh"] and not accept_research_warnings:
                raise RuntimeError(("offline research warning acceptance required", preview["warnings_zh"]))
            bundle = stage / "phase_v2"
            receipt = phase_bundle.write_phase_bundle(plan, bundle, confirmed_warning_sha256=preview["warning_sha256"])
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
                merit=dict(Q_ref=merit.Q_ref, limits=merit.limits.tolist(), multipliers=merit.multipliers.tolist(),
                           penalty=merit.penalty),
                adjoint=dict(second_order_upwind=False, primal_tol=1e-12, cpu_threads=1, controlled_benchmark=False),
                coarea=coarea_audit(settings.topology), official=official, official_limits_Pa=caps,
                official_margin_Pa={key: value - final[key] for key, value in caps.items()},
                improvement_W=final["Q_adv_A"] - base["Q_adv_A"], surrogate_vs_official=discrepancy,
                sample=sample, baseline_qc=baseline_qc, qc=qc, bundle_receipt=receipt,
                warning_sha256=preview["warning_sha256"], warnings_zh=preview["warnings_zh"],
                research_warning_acceptance=accept_research_warnings, software_digests=_software(loaded),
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


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Optimize and certify a local 3D air/water research design.",
        epilog="For the benchmark, use --output RUN --accept-research-warnings. "
               "Expect cut fragments and exposed ports. Inspect manifest.json before any further use.",
    )
    parser.add_argument("--output", type=Path, required=True, help="New directory for both archives and the bundle")
    parser.add_argument("--steps", type=int, default=3, help="Maximum accepted iterations")
    parser.add_argument("--accept-research-warnings", action="store_true",
                        help="Accept recorded geometric warnings for offline research export only")
    args = parser.parse_args(argv)
    _reclaim_abandoned_stages(args.output)
    if args.output.exists() or args.steps < 1:
        parser.error("use a new output directory and a positive step budget")
    _resolve_extensions()
    run = optimize_design(steps=args.steps, progress=lambda row: print(row["metrics"], flush=True))
    manifest = certify_adjoint_design(run, args.output, accept_research_warnings=args.accept_research_warnings)
    print(json.dumps(dict(manifest=str(args.output / "manifest.json"), improvement_W=manifest["improvement_W"],
                          warnings=manifest["warnings_zh"]), ensure_ascii=False))


if __name__ == "__main__":
    main()
