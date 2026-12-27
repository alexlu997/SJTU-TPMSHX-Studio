from __future__ import annotations

from dataclasses import replace
import math
from typing import Any

from tm1.applications.protocol.framing import ProtocolError
from tm1.data_types.compute_config import (
    ComputeConfig,
    ExtrapPolicy,
    FeatureFlags,
    FluidConfig,
    GeometryConfig,
    PartialBCConfig,
    Sco2NuConfig,
    SolverConfig,
    ZoneInputConfig,
    reject_removed_grid_options,
    reject_retired_research_options,
)
from tm1.physical_models.grid import max_cells_3d
from tm1.preprocess.grid_preview import MAX_AXIS_EDGES_SUM

FORMAT = 'tm1.compute-config/1'
DESKTOP_MAX_CELLS = 2_000_000
MAX_SAFE_INT = (1 << 53) - 1

_REQUIRED_TOP_SECTIONS = ('fluid_A', 'fluid_B', 'geometry', 'solver', 'bc_A', 'bc_B')
_ALLOWED_TOP_KEYS = {
    *_REQUIRED_TOP_SECTIONS,
    'zones', 'extrap', 'flags', 'envelope_mode', 'df_mode', 'sco2_nu',
}
_FLUID_TYPES = ('air', 'water', 'sco2', 'co2')
_TPMS_TYPES = ('Gyroid', 'Diamond')
_ENTHALPY_ALGORITHMS = ('legacy_h_fou', 'temperature_fou', 'temperature_sou')
_ENVELOPE_MODES = ('raise', 'warn')
_TEMP_UNITS = ('K', 'C')
_CONVERGENCE_MODES = ('f2',)

_FLUID_KEYS = {'type', 'u_mps', 'T_in_K', 'P_in_Pa', 'mass_flow_kg_s'}
_GEOMETRY_REQUIRED = ('tpms', 'L_dom_m', 'H_dom_m', 'L_cell_mm', 't_wall_mm', 'k_s_W_mK')
_GEOMETRY_KEYS = {*_GEOMETRY_REQUIRED, 'Lz_m', 'delta_levelset'}
_SOLVER_REQUIRED = ('Nx', 'Ny', 'Nz')
_SOLVER_KEYS = set(SolverConfig.__dataclass_fields__)
_BC_KEYS = set(PartialBCConfig.__dataclass_fields__)
_ZONE_KEYS = set(ZoneInputConfig.__dataclass_fields__)
_EXTRAP_KEYS = set(ExtrapPolicy.__dataclass_fields__)
_FLAG_KEYS = set(FeatureFlags.__dataclass_fields__)
_SCO2_NU_KEYS = set(Sco2NuConfig.__dataclass_fields__)

_RETIRED_SOLVER_KEYS = ('alpha_T', 'tol_simple')
_MODEL_H_KEYS = ('model_h_max_iterations', 'model_h_temperature_tol_K', 'model_h_q_relative_tol')
_EOS_CONTROL_KEYS = (
    'ltne_enthalpy_outer',
    'ltne_enthalpy_nsweep',
    'ltne_enthalpy_omega',
    'ltne_enthalpy_tol',
    'ltne_enthalpy_coupled_energy_tol',
    'ltne_enthalpy_equation_energy_tol',
)
_DEFAULT_ZONE = ZoneInputConfig()
_DEFAULT_SCO2_NU = Sco2NuConfig()


def _invalid(field: str, message: str, **details: Any) -> ProtocolError:
    return ProtocolError(-32000, 'input.invalid', message, field=field, **details)


def _check_mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(field, f'{field} must be a JSON object.')
    return value


def _check_unknown_keys(mapping: dict[str, Any], allowed: set[str], prefix: str) -> None:
    for key in sorted(set(mapping) - allowed):
        path = f'{prefix}.{key}' if prefix else key
        raise _invalid(path, f'Unsupported or unknown field: {path}.')


def _check_real(value: Any, field: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(field, f'{field} must be a finite number.')
    if type(value) is int and abs(value) > MAX_SAFE_INT:
        raise _invalid(field, f'{field} integer literal exceeds exact integer range.')
    try:
        num = float(value)
    except OverflowError as exc:
        raise _invalid(field, f'{field} overflows float64 range.') from exc
    if not math.isfinite(num):
        raise _invalid(field, f'{field} must be finite.')
    if positive and num <= 0.0:
        raise _invalid(field, f'{field} must be greater than 0.')
    return num


def _check_int(value: Any, field: str, *, min_value: int | None = None, max_value: int | None = None) -> int:
    if type(value) is not int:
        raise _invalid(field, f'{field} must be an integer.')
    if abs(value) > MAX_SAFE_INT:
        raise _invalid(field, f'{field} exceeds exact integer range.')
    if min_value is not None and value < min_value:
        raise _invalid(field, f'{field} must be >= {min_value}.')
    if max_value is not None and value > max_value:
        raise _invalid(field, f'{field} must be <= {max_value}.')
    return value


def _check_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise _invalid(field, f'{field} must be a boolean.')
    return value


def _check_str(value: Any, field: str, allowed: tuple[str, ...] | None = None) -> str:
    if type(value) is not str:
        raise _invalid(field, f'{field} must be a string.')
    if allowed is not None and value not in allowed:
        raise _invalid(field, f'{field} must be one of {list(allowed)}.')
    return value


def _reject_retired(mapping: dict[str, Any], prefix: str) -> None:
    try:
        reject_retired_research_options(mapping)
    except ValueError as exc:
        bad = [
            k for k in mapping
            if k in (
                'outer_anderson', 'outer_anderson_m', 'outer_anderson_trust', 'outer_anderson_patience',
                'partial_B_closure', 'audit_zero_K_ffB_at_outlet', 'rough_mode', 'roughness_resolved',
            ) or (isinstance(k, str) and k.startswith(('m4_', 'chi_B_', 'audit_h2_')))
        ]
        field = f'{prefix}.{sorted(bad)[0]}' if bad and prefix else (sorted(bad)[0] if bad else (prefix or 'config'))
        raise _invalid(field, str(exc)) from exc


def _reject_removed_grid(mapping: dict[str, Any], prefix: str) -> None:
    try:
        reject_removed_grid_options(mapping, prefix=f'{prefix}.' if prefix else '')
    except ValueError as exc:
        bad = [k for k in ('port_wall_refine', 'wall_refine_3d') if k in mapping]
        field = f'{prefix}.{bad[0]}' if bad and prefix else (bad[0] if bad else prefix)
        raise _invalid(field, str(exc)) from exc


def _parse_geometry(raw: dict[str, Any], *, hx: bool) -> GeometryConfig:
    _check_unknown_keys(raw, _GEOMETRY_KEYS, 'geometry')
    for key in _GEOMETRY_REQUIRED:
        if key not in raw:
            raise _invalid(f'geometry.{key}', f'Missing required field geometry.{key}.')
    tpms = _check_str(raw['tpms'], 'geometry.tpms', _TPMS_TYPES)
    l_dom = _check_real(raw['L_dom_m'], 'geometry.L_dom_m', positive=True)
    h_dom = _check_real(raw['H_dom_m'], 'geometry.H_dom_m', positive=True)
    l_cell = _check_real(raw['L_cell_mm'], 'geometry.L_cell_mm', positive=True)
    t_wall = _check_real(raw['t_wall_mm'], 'geometry.t_wall_mm', positive=True)
    k_s = _check_real(raw['k_s_W_mK'], 'geometry.k_s_W_mK', positive=True)
    if 2.0 * t_wall >= l_cell:
        raise _invalid('geometry.t_wall_mm', 'Desktop TPMS lattice requires 2 * t_wall_mm < L_cell_mm.')
    lz_raw = raw.get('Lz_m')
    lz = None if lz_raw is None else _check_real(lz_raw, 'geometry.Lz_m', positive=True)
    delta_raw = raw.get('delta_levelset', 0.0)
    delta = _check_real(delta_raw, 'geometry.delta_levelset')
    if delta != 0.0 and not hx:
        raise _invalid('geometry.delta_levelset', 'Desktop uniform scope requires geometry.delta_levelset == 0.')
    return GeometryConfig(
        tpms=tpms, L_cell_mm=l_cell, t_wall_mm=t_wall, k_s_W_mK=k_s,
        L_dom_m=l_dom, H_dom_m=h_dom, Lz_m=lz, delta_levelset=delta if hx else 0.0,
    )


def _check_grid_limits(nx: int, ny: int, nz: int) -> None:
    is_3d = nz >= 2
    axis_sum = nx + ny + (nz if is_3d else 0)
    if axis_sum > MAX_AXIS_EDGES_SUM:
        raise _invalid(
            'solver',
            f'Requested axis counts sum to {axis_sum}, exceeding preview limit {MAX_AXIS_EDGES_SUM}.',
        )
    cells = nx * ny * nz
    cap = min(DESKTOP_MAX_CELLS, max_cells_3d()) if is_3d else DESKTOP_MAX_CELLS
    if cells > cap:
        raise _invalid(
            'solver',
            f'Requested cell count {cells:,} exceeds desktop limit {cap:,}.',
        )


def _parse_solver(raw: dict[str, Any], geom: GeometryConfig) -> SolverConfig:
    _reject_retired(raw, 'solver')
    for retired in _RETIRED_SOLVER_KEYS:
        if retired in raw:
            raise _invalid(
                f'solver.{retired}',
                f'Retired solver field solver.{retired} is not accepted; use mom_tol, mass_local_tol, and mass_global_tol.',
            )
    _check_unknown_keys(raw, _SOLVER_KEYS, 'solver')
    for key in _SOLVER_REQUIRED:
        if key not in raw:
            raise _invalid(f'solver.{key}', f'Missing required field solver.{key}.')

    nx = _check_int(raw['Nx'], 'solver.Nx', min_value=1)
    ny = _check_int(raw['Ny'], 'solver.Ny', min_value=1)
    nz = _check_int(raw['Nz'], 'solver.Nz', min_value=1)
    is_3d = nz >= 2
    if is_3d and geom.Lz_m is None:
        raise _invalid('geometry.Lz_m', f'geometry.Lz_m is required when solver.Nz={nz} >= 2.')
    _check_grid_limits(nx, ny, nz)

    defaults = SolverConfig()
    kwargs: dict[str, Any] = {'Nx': nx, 'Ny': ny, 'Nz': nz}

    for key, min_val in (
        ('max_outer_ltne', 2),
        ('max_iter_simple', 1),
        ('model_h_max_iterations', 1),
        ('ltne_enthalpy_outer', 1),
        ('ltne_enthalpy_nsweep', 0),
    ):
        if key in raw:
            v = raw[key]
            kwargs[key] = None if v is None else _check_int(v, f'solver.{key}', min_value=min_val)

    for key in (
        'outer_tol_K', 'T_s_init_K', 'mom_tol', 'mass_local_tol', 'mass_global_tol',
        'model_h_temperature_tol_K', 'model_h_q_relative_tol',
        'ltne_enthalpy_tol', 'ltne_enthalpy_coupled_energy_tol', 'ltne_enthalpy_equation_energy_tol',
    ):
        if key in raw:
            v = raw[key]
            kwargs[key] = None if v is None else _check_real(v, f'solver.{key}', positive=True)

    for key in ('simple_velocity_relaxation', 'ltne_enthalpy_omega'):
        if key in raw:
            v = raw[key]
            if v is None:
                kwargs[key] = None
            else:
                num = _check_real(v, f'solver.{key}', positive=True)
                if num > 1.0:
                    raise _invalid(f'solver.{key}', f'solver.{key} must be in (0, 1].')
                kwargs[key] = num

    if 'convergence_mode' in raw:
        v = raw['convergence_mode']
        kwargs['convergence_mode'] = None if v is None else _check_str(v, 'solver.convergence_mode', _CONVERGENCE_MODES)

    if 'enthalpy_algorithm' in raw:
        kwargs['enthalpy_algorithm'] = _check_str(raw['enthalpy_algorithm'], 'solver.enthalpy_algorithm', _ENTHALPY_ALGORITHMS)
    else:
        kwargs['enthalpy_algorithm'] = defaults.enthalpy_algorithm

    if 'enthalpy_temperature_tol_K' in raw:
        kwargs['enthalpy_temperature_tol_K'] = _check_real(
            raw['enthalpy_temperature_tol_K'], 'solver.enthalpy_temperature_tol_K', positive=True,
        )
    else:
        kwargs['enthalpy_temperature_tol_K'] = defaults.enthalpy_temperature_tol_K

    if 'require_enthalpy_update_on_temperature' in raw:
        kwargs['require_enthalpy_update_on_temperature'] = _check_bool(
            raw['require_enthalpy_update_on_temperature'], 'solver.require_enthalpy_update_on_temperature',
        )

    solver = SolverConfig(**kwargs)
    if solver.enthalpy_algorithm != 'temperature_sou':
        raise _invalid('solver.enthalpy_algorithm', 'Full 2D and 3D runs require solver.enthalpy_algorithm == "temperature_sou".')
    return solver


def _validate_solver_fluid_route(solver: SolverConfig, fluid_a: FluidConfig, fluid_b: FluidConfig, *, is_3d: bool) -> None:
    first_model_h = next((k for k in _MODEL_H_KEYS if getattr(solver, k) is not None), None)
    first_eos = next((k for k in _EOS_CONTROL_KEYS if getattr(solver, k) is not None), None)
    if first_eos is None and solver.require_enthalpy_update_on_temperature:
        first_eos = 'require_enthalpy_update_on_temperature'
    has_real_gas = fluid_a.type in ('sco2', 'co2') or fluid_b.type in ('sco2', 'co2')

    if first_model_h is not None and first_eos is not None:
        raise _invalid(f'solver.{first_model_h}', 'Model-h iteration controls cannot be combined with EOS energy controls.')
    if first_model_h is not None and has_real_gas:
        raise _invalid(
            f'solver.{first_model_h}',
            'Model-h iteration controls require an integral h(T) route (air/water only).',
        )
    if first_eos is not None and not is_3d and not has_real_gas:
        raise _invalid(
            f'solver.{first_eos}',
            'Explicit 2D EOS energy controls require a true-h route (sCO2 or CO2 on at least one side).',
        )


def _parse_fluid(raw: dict[str, Any], side: str, geom: GeometryConfig) -> FluidConfig:
    prefix = f'fluid_{side}'
    _check_unknown_keys(raw, _FLUID_KEYS, prefix)
    for key in ('type', 'T_in_K', 'P_in_Pa'):
        if key not in raw:
            raise _invalid(f'{prefix}.{key}', f'Missing required field {prefix}.{key}.')
    ftype = _check_str(raw['type'], f'{prefix}.type', _FLUID_TYPES)
    t_in = _check_real(raw['T_in_K'], f'{prefix}.T_in_K', positive=True)
    p_in = _check_real(raw['P_in_Pa'], f'{prefix}.P_in_Pa', positive=True)
    raw_mass = raw.get('mass_flow_kg_s')
    mass_flow = None if raw_mass is None else _check_real(raw_mass, f'{prefix}.mass_flow_kg_s', positive=True)
    if mass_flow is not None and geom.Lz_m is None:
        raise _invalid('geometry.Lz_m', f'{prefix}.mass_flow_kg_s requires a positive geometry.Lz_m.')

    has_u = 'u_mps' in raw and raw['u_mps'] is not None
    if mass_flow is None:
        if not has_u:
            raise _invalid(f'{prefix}.u_mps', f'Provide positive {prefix}.u_mps or {prefix}.mass_flow_kg_s.')
        u_mps = _check_real(raw['u_mps'], f'{prefix}.u_mps', positive=True)
    elif has_u:
        u_mps = _check_real(raw['u_mps'], f'{prefix}.u_mps')
    else:
        u_mps = FluidConfig().u_mps
    return FluidConfig(type=ftype, u_mps=u_mps, T_in_K=t_in, P_in_Pa=p_in, mass_flow_kg_s=mass_flow)


def _parse_bc(raw: dict[str, Any], side: str, is_3d: bool) -> PartialBCConfig:
    prefix = f'bc_{side}'
    _check_unknown_keys(raw, _BC_KEYS, prefix)
    if 'dir' not in raw:
        raise _invalid(f'{prefix}.dir', f'Missing required field {prefix}.dir.')
    direction = _check_int(raw['dir'], f'{prefix}.dir', min_value=0, max_value=5 if is_3d else 3)

    in_ctr = _check_real(raw['in_ctr'], f'{prefix}.in_ctr') if 'in_ctr' in raw else 0.0
    in_w = _check_real(raw['in_w'], f'{prefix}.in_w') if 'in_w' in raw else 0.0
    out_ctr = _check_real(raw['out_ctr'], f'{prefix}.out_ctr') if 'out_ctr' in raw else 0.0
    out_w = _check_real(raw['out_w'], f'{prefix}.out_w') if 'out_w' in raw else 0.0
    if (in_w <= 0.0) != (out_w <= 0.0):
        raise _invalid(f'{prefix}.in_w', f'{prefix}.in_w and {prefix}.out_w must both be positive, or both be <= 0.')

    z_vals: dict[str, float | None] = {}
    for key in ('in_z_ctr', 'in_z_w', 'out_z_ctr', 'out_z_w'):
        val = raw.get(key)
        if val is None:
            z_vals[key] = None
        elif not is_3d:
            raise _invalid(f'{prefix}.{key}', f'{prefix}.{key} is not supported in 2D.')
        else:
            z_vals[key] = _check_real(val, f'{prefix}.{key}', positive=key.endswith('_w'))
    if is_3d:
        for end in ('in', 'out'):
            if (z_vals[f'{end}_z_ctr'] is None) != (z_vals[f'{end}_z_w'] is None):
                raise _invalid(f'{prefix}.{end}_z_w', f'{prefix}.{end}_z_ctr and {prefix}.{end}_z_w must be set together.')

    uniform = _check_bool(raw['uniform_inlet_2d'], f'{prefix}.uniform_inlet_2d') if 'uniform_inlet_2d' in raw else False
    if is_3d and uniform:
        raise _invalid(f'{prefix}.uniform_inlet_2d', f'{prefix}.uniform_inlet_2d is only supported in 2D.')

    return PartialBCConfig(
        dir=direction, in_ctr=in_ctr, in_w=in_w, out_ctr=out_ctr, out_w=out_w,
        in_z_ctr=z_vals['in_z_ctr'], in_z_w=z_vals['in_z_w'],
        out_z_ctr=z_vals['out_z_ctr'], out_z_w=z_vals['out_z_w'],
        uniform_inlet_2d=uniform,
    )


def _parse_zones(raw: dict[str, Any], *, hx: bool) -> ZoneInputConfig:
    _check_unknown_keys(raw, _ZONE_KEYS, 'zones')
    if 'enabled' in raw and _check_bool(raw['enabled'], 'zones.enabled'):
        if hx:
            if raw.get('axis') != 'continuous':
                raise _invalid('zones.axis', '仅支持连续控制场。')
            _parse_zones({**raw, 'enabled': False, 'axis': _DEFAULT_ZONE.axis, 'config': None}, hx=False)
            try:
                return ZoneInputConfig(**raw).validate()
            except ValueError as exc:
                raise _invalid('zones.config', str(exc)) from exc
        raise _invalid('zones.enabled', 'Desktop uniform scope does not support enabled zones.')
    if 'axis' in raw and _check_str(raw['axis'], 'zones.axis') != _DEFAULT_ZONE.axis:
        raise _invalid('zones.axis', 'Disabled zones cannot carry non-default axis payload.')
    for key in ('grid', 'config', 'pareto_x_decision'):
        if key in raw and raw[key] is not None:
            raise _invalid(f'zones.{key}', f'Disabled zones cannot carry non-null {key} payload.')
    for key, default_val in (
        ('pareto_y_trans_inlet', _DEFAULT_ZONE.pareto_y_trans_inlet),
        ('pareto_y_trans_outlet', _DEFAULT_ZONE.pareto_y_trans_outlet),
    ):
        if key in raw and _check_real(raw[key], f'zones.{key}') != default_val:
            raise _invalid(f'zones.{key}', f'Disabled zones cannot carry non-default {key} payload.')
    return ZoneInputConfig()


def _parse_extrap(raw: dict[str, Any]) -> ExtrapPolicy:
    _check_unknown_keys(raw, _EXTRAP_KEYS, 'extrap')
    allow = _check_bool(raw['allow'], 'extrap.allow') if 'allow' in raw else False
    return ExtrapPolicy(allow=allow)


def _parse_flags(raw: dict[str, Any]) -> FeatureFlags:
    _reject_retired(raw, 'flags')
    _reject_removed_grid(raw, 'flags')
    _check_unknown_keys(raw, _FLAG_KEYS, 'flags')
    var_rho = _check_bool(raw['variable_rho_cp'], 'flags.variable_rho_cp') if 'variable_rho_cp' in raw else True
    temp_unit = _check_str(raw['temp_unit'], 'flags.temp_unit', _TEMP_UNITS) if 'temp_unit' in raw else 'K'
    if 'fixed_port_x_cells' in raw and raw['fixed_port_x_cells'] is not None:
        raise _invalid('flags.fixed_port_x_cells', 'Research fixed_port_x_cells grids are not supported in desktop scope.')
    for key in ('per_cell_hx_transfer', 'graded_t_study', 'graded_l_study', 'graded_lt_sensitivity_study'):
        if key in raw and _check_bool(raw[key], f'flags.{key}'):
            raise _invalid(f'flags.{key}', f'Research flag flags.{key} is not supported in desktop scope.')
    hx = _check_bool(raw.get('desktop_hx_v1', False), 'flags.desktop_hx_v1')
    return FeatureFlags(variable_rho_cp=var_rho, temp_unit=temp_unit, desktop_hx_v1=hx)


def _parse_sco2_nu(raw: dict[str, Any]) -> Sco2NuConfig:
    _check_unknown_keys(raw, _SCO2_NU_KEYS, 'sco2_nu')
    if 'mode' in raw and _check_str(raw['mode'], 'sco2_nu.mode') != _DEFAULT_SCO2_NU.mode:
        raise _invalid('sco2_nu.mode', 'Desktop scope only supports sco2_nu.mode == "cfd_smooth".')
    for key in ('alpha_D', 'alpha_G'):
        if key in raw and raw[key] is not None:
            raise _invalid(f'sco2_nu.{key}', f'Custom sco2_nu.{key} override is not supported in desktop scope.')
    for key in ('parameter_version', 'source', 'applicability'):
        if key in raw and _check_str(raw[key], f'sco2_nu.{key}') != '':
            raise _invalid(f'sco2_nu.{key}', f'Custom sco2_nu.{key} metadata is not supported in desktop scope.')
    return Sco2NuConfig()


def _infer_field(message: str) -> str:
    for prefix in ('fluid_A', 'fluid_B', 'geometry', 'solver', 'bc_A', 'bc_B', 'zones', 'flags', 'extrap', 'sco2_nu'):
        if f'ComputeConfig.{prefix}.' in message:
            tail = message.split(f'ComputeConfig.{prefix}.', 1)[1]
            name = tail.split('=', 1)[0].split(' ', 1)[0].rstrip(':;,')
            return f'{prefix}.{name}' if name else prefix
        if f'ComputeConfig.{prefix}' in message:
            return prefix
    if 'sCO2 fluid A temperature' in message:
        return 'fluid_A.T_in_K'
    if 'sCO2 fluid B temperature' in message:
        return 'fluid_B.T_in_K'
    if 'V2 geometry' in message:
        return 'geometry'
    return 'config'


def _translate_validation_error(exc: ValueError) -> ProtocolError:
    diag = getattr(exc, 'diagnostic', None)
    details: dict[str, Any] = {}
    field = _infer_field(str(exc))
    if isinstance(diag, dict):
        diag_details = diag.get('details')
        if isinstance(diag_details, dict):
            if isinstance(diag_details.get('field'), str) and diag_details['field']:
                field = diag_details['field']
            if isinstance(diag_details.get('side'), str):
                details['side'] = diag_details['side']
            if 'bounds_Pa' in diag_details:
                details['bounds'] = list(diag_details['bounds_Pa'])
            elif 'max_Pa' in diag_details:
                details['bounds'] = [0.0, diag_details['max_Pa']]
        details['causes'] = [diag]
    return ProtocolError(-32000, 'input.invalid', str(exc), field=field, **details)


def _decode(data: Any, *, hx: bool, draft: bool = False) -> tuple[ComputeConfig, int, str]:
    if not isinstance(data, dict):
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.config: expected object', path='params.config')
    if 'domain' in data:
        raise _invalid('domain', 'Legacy domain configuration format is not supported; provide a canonical ComputeConfig.')
    _reject_retired(data, '')
    _check_unknown_keys(data, _ALLOWED_TOP_KEYS, '')
    for section in _REQUIRED_TOP_SECTIONS:
        if section not in data:
            raise _invalid(section, f'Missing required section: {section}.')
        _check_mapping(data[section], section)

    geom = _parse_geometry(data['geometry'], hx=hx)
    solver = _parse_solver(data['solver'], geom)
    is_3d = solver.Nz >= 2
    fluid_a = _parse_fluid(data['fluid_A'], 'A', geom)
    fluid_b = _parse_fluid(data['fluid_B'], 'B', geom)
    _validate_solver_fluid_route(solver, fluid_a, fluid_b, is_3d=is_3d)
    bc_a = _parse_bc(data['bc_A'], 'A', is_3d)
    bc_b = _parse_bc(data['bc_B'], 'B', is_3d)

    zones = _parse_zones(_check_mapping(data['zones'], 'zones'), hx=hx) if 'zones' in data else ZoneInputConfig()
    extrap = _parse_extrap(_check_mapping(data['extrap'], 'extrap')) if 'extrap' in data else ExtrapPolicy()
    flags = _parse_flags(_check_mapping(data['flags'], 'flags')) if 'flags' in data else FeatureFlags()
    envelope_mode = _check_str(data['envelope_mode'], 'envelope_mode', _ENVELOPE_MODES) if 'envelope_mode' in data else 'raise'
    if not hx and 'desktop_hx_v1' in data.get('flags', {}):
        raise _invalid('flags.desktop_hx_v1', '此 Worker 未启用桌面实验标定。')
    if hx and (flags.desktop_hx_v1 or data.get('df_mode') == 'experimental'):
        from dataclasses import asdict
        from tm1.physical_models.nu_correlations import sco2_effective_nu_config
        sco2_nu = sco2_effective_nu_config()
        if data.get('sco2_nu') != asdict(sco2_nu):
            raise _invalid('sco2_nu', '实验换热参数必须匹配完整发布资源。')
        df_mode = _check_str(data.get('df_mode'), 'df_mode', ('experimental',))
        if not flags.desktop_hx_v1 or not extrap.allow:
            raise _invalid('flags.desktop_hx_v1', '实验标定策略与外推设置不匹配。')
    else:
        df_mode = _check_str(data.get('df_mode', 'cfd_smooth'), 'df_mode', ('cfd_smooth',))
        sco2_nu = _parse_sco2_nu(_check_mapping(data.get('sco2_nu', {}), 'sco2_nu'))
        if hx and not draft:
            raise _invalid('df_mode', '历史原口径 · cfd_smooth 仅可回放，请先复制为实验标定草稿。')

    cfg = ComputeConfig(
        fluid_A=fluid_a, fluid_B=fluid_b, geometry=geom, solver=solver,
        bc_A=bc_a, bc_B=bc_b, zones=zones, extrap=extrap, flags=flags,
        envelope_mode=envelope_mode, df_mode=df_mode, sco2_nu=sco2_nu,
    )
    try:
        if draft:
            from tm1.preprocess.desktop_hx import desktop_config
            cfg = desktop_config(cfg)
        else:
            cfg.validate()
    except ValueError as exc:
        raise _translate_validation_error(exc) from exc

    dimension = 3 if cfg.is_3d else 2
    geometry_model = 'co2' if 'co2' in (cfg.fluid_A.type, cfg.fluid_B.type) else 'tpms'
    return cfg, dimension, geometry_model


def decode_desktop_config(data: Any) -> tuple[ComputeConfig, int, str]:
    """Read the original desktop protocol."""
    return _decode(data, hx=False)


def decode_archived(data: Any) -> tuple[ComputeConfig, int, str]:
    """Decode a sealed snapshot. Do not fill omitted keys in history."""
    hx = isinstance(data, dict) and isinstance(data.get('flags'), dict) and data['flags'].get('desktop_hx_v1') is True
    result = _decode(data, hx=hx)
    if result[0].to_dict() != data:
        raise _invalid('config', '归档缺少规范字段或包含冲突设置。')
    return result


def require_executable(data: Any) -> tuple[ComputeConfig, int, str]:
    result = _decode(data, hx=True)
    if result[0].to_dict() != data:
        raise _invalid('config', '请重新预检完整实验标定快照。')
    return result


def normalize_draft(config: Any) -> dict[str, Any]:
    from tm1.preprocess.desktop_hx import _digest, resources_sha256
    cfg, dimension, geometry_model = _decode(config, hx=True, draft=True)
    data = cfg.to_dict()
    changes = [
        dict(field=k, before=config.get(k), after=data[k])
        for k in ('flags', 'df_mode', 'extrap', 'sco2_nu') if data[k] != config.get(k)
    ]
    return dict(format=FORMAT, config=data, dimension=dimension, geometry_model=geometry_model,
                changes=changes, source_sha256=_digest(config), resources_sha256=resources_sha256(),
                migration='复制后改用实验标定外推' if not config.get('flags', {}).get('desktop_hx_v1') else None)


def normalize_config(config: Any) -> dict[str, Any]:
    """Validate and return one canonical desktop ComputeConfig document without altering grid counts."""
    cfg, dimension, geometry_model = decode_desktop_config(config)
    return {
        'format': FORMAT,
        'config': cfg.to_dict(),
        'dimension': dimension,
        'geometry_model': geometry_model,
    }


def suggest_grid_from_config(config: Any, *, hx=False) -> dict[str, Any]:
    """Validate one desktop ComputeConfig and return a copy with recommended solver grid counts."""
    from tm1.applications.worker.query import geometry as calc_geometry, suggest_grid as calc_suggest_grid

    draft = normalize_draft(config) if hx else {}
    cfg, dimension, geometry_model = require_executable(draft['config']) if hx else decode_desktop_config(config)
    geom_info = calc_geometry(
        cfg.geometry.tpms, cfg.geometry.L_cell_mm, cfg.geometry.t_wall_mm,
        cfg.geometry.k_s_W_mK, geometry_model,
    )
    d_h_m = float(geom_info['D_h_m'])
    if not math.isfinite(d_h_m) or d_h_m <= 0.0:
        raise _invalid('geometry', 'Calculated hydraulic diameter must be finite and positive.')

    try:
        counts = calc_suggest_grid(
            dimension, cfg.geometry.L_dom_m, cfg.geometry.H_dom_m, d_h_m,
            alpha=0.4 if dimension == 2 else None,
            Lz_m=cfg.geometry.Lz_m if dimension == 3 else None,
        )
    except ValueError as exc:
        raise _invalid('geometry', str(exc)) from exc

    nx, ny, nz = int(counts['Nx']), int(counts['Ny']), int(counts['Nz'])
    _check_grid_limits(nx, ny, nz)
    updated = replace(cfg, solver=replace(cfg.solver, Nx=nx, Ny=ny, Nz=nz))
    try:
        updated.validate()
    except ValueError as exc:
        raise _translate_validation_error(exc) from exc

    return {
        'format': FORMAT,
        **draft,
        'config': updated.to_dict(),
        'dimension': dimension,
        'geometry_model': geometry_model,
        'D_h_m': d_h_m,
    }
