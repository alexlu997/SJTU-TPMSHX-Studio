from contextlib import contextmanager
import math

from tm1.applications.protocol.framing import ProtocolError

GEOMETRY_KEYS = {
    'epsilon': 'porosity_frac', 'epsilon_A': 'porosity_A_frac', 'epsilon_B': 'porosity_B_frac',
    'A_0': 'a_s_1_m', 'D_h': 'D_h_m', 'K_ss': 'K_ss_W_mK',
}
POINT_KEYS = {
    **GEOMETRY_KEYS, 'Re': 'Re', 'Nu': 'Nu', 'K_df': 'K_df_m2', 'cF_df': 'cF_df_1_m',
    'dP_per_L': 'dP_per_L_Pa_m', 'H_sf': 'H_sf_W_m2K', 'K_ff': 'K_ff_W_mK',
    'rho': 'rho_kg_m3', 'mu': 'mu_Pa_s', 'k_f': 'k_f_W_mK',
}

def _validate_wall_cell(cell, wall):
    if wall >= cell:
        raise ProtocolError(-32000, 'input.invalid', 'Use a wall thinner than the cell length.', field='t_wall_mm')

@contextmanager
def _physical_input(field, correction):
    try:
        yield
    except ValueError as exc:
        diagnostic = getattr(exc, 'diagnostic', None)
        if type(exc) is not ValueError or diagnostic is not None and diagnostic['code'] != 'stage.invalid_input':
            raise
        details = {'causes': [diagnostic]} if diagnostic is not None else {}
        message = correction if diagnostic is not None else f'{correction} {exc}'
        raise ProtocolError(-32000, 'input.invalid', message, field=field, **details) from exc

def geometry(topology, L_cell_mm, t_wall_mm, k_s_W_mK, geometry_model):
    _validate_wall_cell(L_cell_mm, t_wall_mm)
    if geometry_model == 'co2':
        from tm1.physical_models.co2_correlations import geometry as calculate
    else:
        from tm1.physical_models.tpms_calc import geometry as calculate
    with _physical_input('geometry', 'Check the cell length and wall thickness for this geometry model.'):
        result = calculate(topology, L_cell_mm, t_wall_mm, k_s_W_mK)
    return {name: result[key] for key, name in GEOMETRY_KEYS.items()}

def suggest_grid(dimension, L_dom_m, H_dom_m, D_h_m, *, alpha=None, Lz_m=None):
    if dimension == 2:
        from tm1.physical_models.tpms_calc import adaptive_grid
        nx, ny = adaptive_grid(L_dom_m, H_dom_m, D_h_m, alpha)
        return dict(Nx=nx, Ny=ny, Nz=1)
    from tm1.physical_models.grid import suggest_grid_3d
    nx, ny, nz = suggest_grid_3d(L_dom_m, H_dom_m, Lz_m, D_h_m)
    return dict(Nx=nx, Ny=ny, Nz=nz)

def tpms_point(topology, L_cell_mm, t_wall_mm, u_mps, T_in_K, P_in_Pa, k_s_W_mK, fluid,
               sco2_nu, co2_geometry, df_mode, *, hx=False):
    _validate_wall_cell(L_cell_mm, t_wall_mm)
    from tm1.data_types.compute_config import Sco2NuConfig
    from tm1.physical_models.design_fluids import nu_re_window
    from tm1.physical_models.tpms_calc import compute
    if hx:
        from dataclasses import asdict
        from tm1.physical_models.nu_correlations import sco2_effective_nu_config
        if df_mode != 'experimental' or sco2_nu != asdict(sco2_effective_nu_config()):
            raise ProtocolError(-32000, 'input.invalid', '请使用完整实验标定策略。', field='sco2_nu')
    selection = Sco2NuConfig(**sco2_nu)
    try:
        selection.validate()
    except ValueError as exc:
        raise ProtocolError(-32000, 'input.invalid', str(exc), field='sco2_nu') from exc
    extra = {}
    with _physical_input('inlet', 'Check the cell dimensions and inlet conditions for the selected fluid.'):
        # HX uses the property query only for geometry, thermal and fluid properties.
        point = compute(topology, L_cell_mm, t_wall_mm, u_mps, T_in_K, P_in_Pa, k_s_W_mK,
                        fluid_type=fluid, sco2_nu=selection, co2_geometry=co2_geometry,
                        **({} if hx else {'df_mode': df_mode}))
        if hx:
            from tm1.cpp_interface import _native_df
            from tm1.physical_models._native_gateway import pressure_gradient
            from tm1.preprocess.desktop_hx import drag_basis, _thermal
            k0, f0 = _native_df.fixed(topology, L_cell_mm, t_wall_mm)
            scale = _native_df.resolve_hx_v1(topology, fluid, L_cell_mm, t_wall_mm).item()
            point['K_df'], point['cF_df'] = k0.item(), f0.item() * scale
            basis = drag_basis(topology, fluid, None)
            reasons = ['measurement_unverified']
            if basis['source_fluid'] != fluid:
                reasons.append('fluid_transfer')
            if fluid == 'sco2' and topology == 'Diamond':
                reasons.append('topology_transfer')
            if not nu_re_window(fluid)[0] <= point['Re'] <= nu_re_window(fluid)[1]:
                reasons.append('nu_re')
            extra['calibration_evidence'] = dict(
                version='PointCalibration/v1', stage='point', **basis,
                measured_match=False, status='extrapolated', reason_codes=reasons,
                sK=1.0, sF=scale, pressure_multiplier_applied=False, thermal=_thermal(basis, sco2_nu))
            point['dP_per_L'] = pressure_gradient(point['rho'], point['mu'], u_mps, point['K_df'], point['cF_df'])
    return {**{name: point[key] for key, name in POINT_KEYS.items()}, 're_window': list(nu_re_window(fluid)), **extra}

def _config(data, hx):
    if hx:
        from .case_config import require_executable
        return require_executable(data)[0]
    if hx is False and isinstance(data, dict) and isinstance(data.get('flags'), dict) and data['flags'].get('desktop_hx_v1'):
        raise ProtocolError(-32000, 'input.invalid', '此 Worker 未启用桌面实验标定。', field='flags.desktop_hx_v1')
    from tm1.data_types.compute_config import ComputeConfig, _decode_canonical_settings
    try:
        return ComputeConfig(**_decode_canonical_settings(ComputeConfig, data, prepared_grid=False))
    except ValueError as exc:
        raise ProtocolError(-32000, 'input.invalid', str(exc), field='config') from exc

def resolve_inlet_flow(config, include_mass_flows=False, *, hx=None):
    from tm1.preprocess.api import prepare_inlet_mass_capacities, resolve_inlet_flow_config

    cfg = _config(config, hx)
    resolved = resolve_inlet_flow_config(cfg)
    result = dict(u_A_mps=resolved.fluid_A.u_mps, u_B_mps=resolved.fluid_B.u_mps)
    if include_mass_flows:
        fluids = {'A': cfg.fluid_A, 'B': cfg.fluid_B}
        capacities = (prepare_inlet_mass_capacities(cfg)
                      if any(f.mass_flow_kg_s is None for f in fluids.values()) else {})
        for side, fluid in fluids.items():
            result[f'mass_flow_{side}_kg_s'] = (fluid.mass_flow_kg_s if fluid.mass_flow_kg_s is not None
                                                else fluid.u_mps * capacities[side])
    return result

def preflight(config, *, hx=False):
    from tm1.preprocess.preflight import InvalidGeometryError, preflight_config
    try:
        cfg = _config(config, hx)
        report = preflight_config(cfg)
    except InvalidGeometryError as exc:
        raise ProtocolError(-32000, 'input.invalid', str(exc), field='geometry') from exc
    result = {name: [dict(code=None, message=text, details={}) for text in getattr(report, name)]
            for name in ('errors', 'warnings', 'info')}

    if hx:
        result['calibration_evidence'] = report.calibration_evidence
        if cfg.is_3d:
            g = cfg.geometry
            result['mesh_risk'] = _mesh_risk([g.L_dom_m, g.H_dom_m, g.Lz_m],
                                             cfg.zones.config['L_bounds'][0] if cfg.zones.enabled else g.L_cell_mm)
    return result


def _mesh_risk(domain_m, cell_mm):
    from tm1.postprocess.lattice_mesh import (
        DETAIL_SAMPLES_PER_CELL, MAX_SAMPLE_POINTS, compute_sample_shape,
    )

    cell_m = cell_mm * 1e-3
    risk = {}
    for detail in DETAIL_SAMPLES_PER_CELL:
        try:
            count = math.prod(compute_sample_shape(domain_m, cell_m, detail))
        except ValueError:
            # An axis overflow has no exact sample count. Keep the grid preview usable.
            return None
        # The two solid surfaces can exceed the geometry caps before the sample cap.
        # Use this threshold only for a warning. Never reject a phase or a detail here.
        dense = detail == 'high' and math.prod(span / cell_m for span in domain_m) >= 1200
        risk[detail] = dict(sample_points=count, sample_limit=MAX_SAMPLE_POINTS,
                            sample_exceeded=count > MAX_SAMPLE_POINTS, high_density_solid=dense)
    return risk


def preview_grid(config, *, hx=False):
    if hx:
        _config(config, True)
    from tm1.preprocess.grid_preview import preview_grid_config
    try:
        grid = preview_grid_config(config)
    except ValueError as exc:
        raise ProtocolError(-32000, 'input.invalid', str(exc), field='config') from exc
    geom = config['geometry']
    if grid['dimension'] == 3 and not grid['errors'] and 'L_cell_mm' in geom and 't_wall_mm' in geom:
        zones = config.get('zones') or {}
        cell = zones['config']['L_bounds'][0] if hx and zones.get('enabled') else geom['L_cell_mm']
        if risk := _mesh_risk(grid['domain_m'], cell):
            grid['mesh_risk'] = risk
    return grid

def normalize_config(config, *, hx=False):
    if hx:
        from .case_config import normalize_draft
        return normalize_draft(config)
    from tm1.applications.worker.case_config import normalize_config as _normalize
    return _normalize(config)

def suggest_grid_from_config(config, *, hx=False):
    from tm1.applications.worker.case_config import suggest_grid_from_config as _suggest
    return _suggest(config, hx=hx)

def warm_geometry():
    from tm1.data_types.compute_config import GeometryConfig
    from tm1.physical_models.df_surrogate.predict import predict_K_cF
    from tm1.physical_models.tpms_calc import geometry
    g = GeometryConfig()
    geometry(g.tpms, g.L_cell_mm, g.t_wall_mm, g.k_s_W_mK)
    predict_K_cF(g.tpms, g.L_cell_mm, g.t_wall_mm, 0.4)
