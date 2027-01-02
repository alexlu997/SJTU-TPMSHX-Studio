"""Pack a validated full case for the native steady discrete adjoint."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
import os

import numpy as np

from tm1.cpp_interface import extensions
from tm1.cpp_interface.solver_library import saved_plane, saved_volume
from tm1.data_types.compute_config import ComputeConfig
from tm1.preprocess.api import prepare_case

METRICS = extensions.ADJOINT_METRICS
FIELDS = ('K', 'cF', 'eps_A', 'eps_B', 'A0_A', 'A0_B', 'Dh_A', 'Dh_B', 'k_ss', 'L')


def _identity(value):
    """Hash all array bytes and frame each saved stage input."""
    digest = sha256()

    def visit(obj):
        if isinstance(obj, dict):
            digest.update(b'{')
            for key in sorted(obj):
                visit(key)
                visit(obj[key])
            digest.update(b'}')
        elif isinstance(obj, (list, tuple)):
            digest.update(b'[')
            for item in obj:
                visit(item)
            digest.update(b']')
        elif isinstance(obj, np.ndarray):
            visit((obj.dtype.str, obj.shape))
            digest.update(memoryview(obj).cast('B'))
        else:
            data = repr(obj).encode('utf-8')
            digest.update(len(data).to_bytes(8, 'little'))
            digest.update(data)

    visit(value)
    return digest.hexdigest()


def _module():
    path = os.environ.get('TPMSHX_NATIVE_SOLVER_EXTENSION')
    extensions.require_adjoint_capability(path)
    return extensions.load('solver', path).module


def adjoint_capabilities() -> dict:
    """Return the features of the selected native adjoint solver."""
    return extensions.adjoint_capabilities()


def _check_preconditioner(value: str) -> None:
    if not isinstance(value, str) or value not in ('frozen', 'continuity_shift'):
        raise ValueError('invalid adjoint preconditioner')


def cancel_token():
    """Create a native flag. Call its cancel method from another thread."""
    return _module().AdjointCancel()


@dataclass(frozen=True)
class PreparedAdjoint:
    prepared: dict
    controls: dict
    preconditioner: str = 'frozen'

    def solve(self, objectives: Sequence[str | dict] = METRICS, *, options: dict | None = None, cancel=None,
              surrogate_fields: Mapping[str, np.ndarray] | None = None, values_only: bool = False) -> dict:
        """Evaluate the prepared case or a separate geometry_surrogate_v1 design."""
        data = self.prepared
        if surrogate_fields is not None:
            if not set(FIELDS).issubset(surrogate_fields):
                raise ValueError('geometry_surrogate_v1 requires all ten physical fields')
            data = dict(data, adjoint_source='geometry_surrogate_v1', adjoint_fields=dict(surrogate_fields),
                        values_only=values_only)
        elif values_only:
            raise ValueError('values_only requires a research design')
        return self._call(data, objectives, options, cancel)

    def _call(self, data, objectives, options, cancel):
        rows = [dict(id=obj, weights={obj: 1.0}) if isinstance(obj, str) else obj for obj in objectives]
        module = _module()
        settings = dict(options or {})
        # Keep the ABI 1 settings digest for calls with implicit defaults.
        if self.preconditioner != 'frozen':
            settings.setdefault('preconditioner', self.preconditioner)
        if hasattr(module, 'adjoint_capabilities'):
            return module.adjoint_v1(data, self.controls, rows, settings, cancel)

        # Published ABI 1 builds only accept the implicit frozen preconditioner.
        selected = settings.pop('preconditioner', 'frozen')
        _check_preconditioner(selected)
        if selected != 'frozen':
            raise ValueError('the loaded ABI 1 solver does not support the continuity_shift preconditioner')
        result = module.adjoint_v1(data, self.controls, rows, settings, cancel)
        diag = result['diagnostics']
        result['meta'] = dict(preconditioner=selected, branch_fingerprint_str=str(diag['branch_fingerprint']),
                              active_fingerprint_str=str(diag['active_fingerprint']))
        if result['status'] != 'ok' or data.get('values_only', False):
            result.update(gradients={}, partial_u_in={}, partial_reference={})
        result['has_partial_gradient'] = False
        return result

    def _test_perturb(self, fields, *, u_shift=(0.0, 0.0), objectives=METRICS, options=None, values_only=True):
        """Rebuild dependent quantities for FD checks. Do not create an official result."""
        data = dict(self.prepared, adjoint_source='test_perturbation_v1', adjoint_fields=fields,
                    test_u_shift=tuple(map(float, u_shift)), values_only=values_only)
        return self._call(data, objectives, options, None)


def prepare_adjoint(config: ComputeConfig, *, second_order_upwind: bool | None = None,
                    primal_tol: float | None = 1e-12, cpu_threads: int = 1,
                    controlled_benchmark: bool = False, preconditioner: str = 'frozen') -> PreparedAdjoint:
    """Use a private tolerance override. None preserves all forward controls."""
    from tm1.solvers import full_2d, full_3d

    _check_preconditioner(preconditioner)
    module = _module()
    sides = (config.fluid_A, config.fluid_B)
    fixed = tuple(side.mass_flow_kg_s is not None for side in sides)
    if primal_tol is not None:
        solver = replace(config.solver, mom_tol=primal_tol, mass_local_tol=primal_tol, mass_global_tol=primal_tol,
                         outer_tol_K=primal_tol, max_outer_ltne=config.solver.max_outer_ltne or 100,
                         max_iter_simple=config.solver.max_iter_simple or 5000)
        if any(side.type in ('sco2', 'co2') for side in sides):
            # EOS stages reject model-h iteration controls, also for mixed pairs.
            solver = replace(solver, enthalpy_temperature_tol_K=primal_tol,
                             ltne_enthalpy_coupled_energy_tol=primal_tol,
                             ltne_enthalpy_equation_energy_tol=primal_tol)
        else:
            solver = replace(solver, model_h_temperature_tol_K=primal_tol, model_h_q_relative_tol=primal_tol)
        config = replace(config, solver=solver)
    config.validate(_native_preparation=True)
    case = prepare_case(config, case_id='adjoint')
    if config.is_3d:
        checked = saved_volume.mesh_shape(case, module)
        if checked is None:
            full_3d.validate_saved_axes(case)
        saved = saved_volume.saved_case(case, *full_3d.validate_saved_case(case, checked))
        controls = saved_volume.request(case.parameters)
    else:
        checked = saved_plane.mesh_shape(case, module)
        params, prepared, experiment = full_2d.saved_inputs(
            case, full_2d.execution_grid(case, checked), checked_geometry=checked is not None,
            port_windows_fit=module.plane_port_windows_fit)
        saved = saved_plane.saved_case(case, params, prepared, experiment)
        controls = saved_plane.request(params)
    controls.update(fixed_mass=fixed, cpu_threads=cpu_threads, controlled_benchmark=controlled_benchmark,
                    second_order_upwind=not config.is_3d if second_order_upwind is None else second_order_upwind)
    return PreparedAdjoint(saved, controls, preconditioner)


def adjoint(config: ComputeConfig, objectives: Sequence[str | dict] = METRICS, *,
            options: dict | None = None, cancel=None, **controls) -> dict:
    """Return the native ABI 1 result. Check status before use."""
    return prepare_adjoint(config, **controls).solve(objectives, options=options, cancel=cancel)
