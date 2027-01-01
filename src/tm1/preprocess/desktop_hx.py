"""Identify the desktop model and verify its local fields and calibration evidence."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
import hashlib
from importlib.resources import files
import json
import math

import numpy as np

from tm1.cpp_interface import _native_df
from tm1.data_types.portable_data import mutable_data
from tm1.model_configs.model_parameters import load_preparation_df_parameters
from tm1.physical_models.nu_correlations import sco2_effective_nu_config

POLICY = 'desktop_hx_v1'
_VERSION = 'CalibrationEvidence/v1'
_RESOURCES = files('tm1.model_configs')
_SPEC = json.loads((_RESOURCES / 'desktop_hx_v1.json').read_text(encoding='utf8'))
_DF = load_preparation_df_parameters()
_HX = _DF['hx']


def measurement_index_available():
    """Return True only when an approved empirical combination index is bundled."""
    index = _SPEC.get('measurement_index')
    return isinstance(index, Mapping) and bool(index)


def require_capability(module):
    if getattr(module, 'A1_INTERFACE_VERSION', None) != 1:
        raise RuntimeError('缺少 desktop_hx_v1 原生计算能力，请重新安装配套原生库。')


def desktop_config(config):
    """Select the desktop policy on a copy. Keep the supplied controls."""
    return replace(
        config,
        flags=replace(config.flags, desktop_hx_v1=True),
        df_mode='experimental',
        extrap=replace(config.extrap, allow=True),
        sco2_nu=sco2_effective_nu_config(),
    ).validate()


def _digest(data):
    raw = json.dumps(mutable_data(data), sort_keys=True, allow_nan=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()


def _hash_field(field):
    return hashlib.sha256(np.ascontiguousarray(field, dtype='<f8')).hexdigest()


def _resource_bytes():
    names = (
        'desktop_hx_v1',
        'preparation_df_v1',
        'model_parameters_v1',
        'co2_segment2_v1',
        'sco2_effective_nu',
    )
    return {name: (_RESOURCES / (name + '.json')).read_bytes().replace(b'\r\n', b'\n') for name in names}


def _resource_digest(resources):
    return _digest({name: hashlib.sha256(data).hexdigest() for name, data in resources.items()})


def resources_sha256():
    """Sign the LF form of each model file."""
    return _resource_digest(_resource_bytes())


def accepted_resources_sha256():
    """Rebuild both historical byte forms from the same five files."""
    lf = _resource_bytes()
    crlf = {name: data.replace(b'\n', b'\r\n') for name, data in lf.items()}
    return _resource_digest(lf), _resource_digest(crlf)


class _DragBasis(dict):
    """Compare a generated basis to an archive without changing its sealed bytes."""

    def __eq__(self, other):
        if not isinstance(other, Mapping):
            return NotImplemented
        if self.get('resources_sha256') == other.get('resources_sha256'):
            return dict.__eq__(self, dict(other))
        accepted = accepted_resources_sha256()
        return (self.get('resources_sha256') in accepted and other.get('resources_sha256') in accepted
                and dict(self, resources_sha256=other['resources_sha256']) == dict(other))

    def __ne__(self, other):
        return not self == other


def drag_basis(topology, fluid, side):
    source = 'sco2' if fluid == 'co2' else fluid
    if source == 'air':
        campaign = (
            _HX['gyroid_air_calibration']['version'] if topology == 'Gyroid' else _SPEC['campaign']['water']
        )
    else:
        campaign = _SPEC['campaign'][source]
    return _DragBasis(
        policy_id=POLICY,
        formula_version=_SPEC['formula_version'],
        resources_sha256=resources_sha256(),
        geometry_model=_SPEC['geometry_model'],
        topology=topology,
        side=side,
        fluid=fluid,
        source_fluid=source,
        campaign=campaign,
        transfer_law=_SPEC['transfer_law'][fluid],
        Nu_version=sco2_effective_nu_config().parameter_version,
    )


def _ports_match(port, dims, partial):
    direction = port['dir']
    stream = direction // 2
    width, depth = [v for i, v in enumerate(dims) if i != stream]

    def close(a, b):
        return a is not None and b is not None and math.isclose(a, b, rel_tol=_SPEC['size_rtol'])

    if any(
        not (
            close(port.get(k + '_z_w', depth), depth) and close(port.get(k + '_z_ctr', depth / 2), depth / 2)
        )
        for k in ('in', 'out')
        if depth is not None
    ):
        return False
    if partial:
        return (
            direction in (2, 3)
            and all(close(port[k + '_w'], _HX['domain_m'][1]) for k in ('in', 'out'))
            and all(
                close(x, y)
                for x, y in zip(
                    sorted([port['in_ctr'], port['out_ctr']]), _SPEC['cold_port_centres_m'], strict=True
                )
            )
        )
    return direction in (0, 1) and all(
        close(port[k + '_w'], width) and close(port[k + '_ctr'], width / 2) for k in ('in', 'out')
    )


def _reason(side, code, observed, reference=None, unit='-', count=1, sample=None, target='drag'):
    return dict(
        side=side,
        code=code,
        observed=observed,
        reference=reference,
        unit=unit,
        count=int(count),
        sample_index=sample,
        target=target,
    )


def _seal(record):
    reasons = []
    for side in record['sides'].values():
        side['reasons'].sort(key=lambda r: (r['target'], r['side'], r['code']))
        reasons.extend(side['reasons'])
    reasons.sort(key=lambda r: (r['target'], r['side'], r['code']))
    overall = record['overall'] = dict(status='extrapolated', reasons=reasons)
    overall['evidence_sha256'] = _digest(record)
    return record


def attach(config, design, params, hx, grid, targets=None):
    if not hx:
        raise ValueError('missing desktop HX native fields')
    design.update(hx)
    lengths, walls = hx['sampled_L_mm'], hx['sampled_t_mm']
    shape = lengths.shape
    ge = config.geometry
    continuous = config.zones.enabled
    dims = [ge.L_dom_m, ge.H_dom_m, ge.Lz_m]
    layout = ('XYZ' if 'n_ctrl_z' in config.zones.config else 'XY') if continuous else 'uniform'
    pair = [config.fluid_A.type, config.fluid_B.type]
    params[POLICY] = True
    params['df_mode'] = config.df_mode
    params['sco2_nu'] = asdict(config.sco2_nu)
    if not config.is_3d:
        params['df_application'] = {s: params['flow_inputs'][s]['metadata'] for s in 'AB'}
        design['K_m2'], design['cF_per_m'] = _native_df.fixed(ge.tpms, lengths, walls)
    record = dict(
        version=_VERSION,
        policy_id=POLICY,
        dimension=len(shape),
        layout=layout,
        geometry_model=_SPEC['geometry_model'],
        formula_version=_SPEC['formula_version'],
        resources_sha256=resources_sha256(),
        stage='prepared',
        sides={},
        config_sha256=_digest(config.to_dict()),
        control_sha256=_digest(params.get('continuous_field')),
        delta_levelset=ge.delta_levelset,
        grid_sha256={k: _hash_field(grid[k]) for k in ('dx', 'dy', 'dz') if k in grid},
        startup_sha256=[_hash_field(v) for v in params.get('hx_bootstrap', ())],
        fields_sha256={k: _hash_field(v) for k, v in design.items() if isinstance(v, np.ndarray)},
    )
    params['calibration_evidence'] = record
    for j, label in enumerate('AB'):
        inlet = getattr(config, 'fluid_' + label)
        fluid, speed, topology = inlet.type, inlet.u_mps, ge.tpms
        basis = drag_basis(topology, fluid, label)
        source = basis['source_fluid']
        app = params['df_application'][label]
        app.update(
            drag_basis=basis,
            transfer_policy=POLICY,
            pressure_multiplier_applied=False,
            campaign=basis['campaign'],
            scope='HX-effective',
            inlet_u_mps=speed,
        )
        sf = hx.get('forchheimer_scale_' + label)
        if continuous:
            app.update(
                scale_F_mode='field',
                scale_F=1.0,
                scale_F_sha256=_hash_field(sf),
                scale_F_min=float(sf.min()),
                scale_F_max=float(sf.max()),
            )
        else:
            app.update(scale_F_mode='scalar')
        drag = dict(
            mode='experimental',
            campaign=basis['campaign'],
            scope=app['scope'],
            transfer_law=basis['transfer_law'],
            sK=app['scale_K'],
            sF_mode=app['scale_F_mode'],
            sF_or_range=[app['scale_F_min'], app['scale_F_max']] if continuous else app['scale_F'],
            field_shape=list(shape) if continuous else [],
            order='C-physical',
            field_sha256=app.get('scale_F_sha256'),
            applied_at='solver_permutation'
            if config.is_3d
            else 'before_row_mean'
            if continuous
            else 'prepared_rows',
            pressure_multiplier_applied=False,
        )
        thermal = _thermal(basis, params['sco2_nu'])
        other = getattr(config, 'fluid_' + 'BA'[j])
        role = 'hot' if inlet.T_in_K > other.T_in_K else 'cold' if inlet.T_in_K < other.T_in_K else 'equal'
        reasons = []
        row = record['sides'][label] = dict(
            fluid=fluid,
            role=role,
            topology=topology,
            resolved_u_mps=speed,
            mass_flow_basis='total'
            if targets is not None or inlet.mass_flow_kg_s is not None
            else 'velocity',
            prescribed_mass_kg_s=targets[j] if targets is not None else inlet.mass_flow_kg_s,
            source_fluid=source,
            drag=drag,
            thermal=thermal,
            drag_basis=basis,
            measured_match=False,
            campaign_record_id=None,
            window_match={},
            reasons=reasons,
        )
        port = params['fluid_' + label + '_cfg' if config.is_3d else 'cfg' + label]
        settings = None
        if (
            not config.flags.variable_rho_cp
            or config.solver.convergence_mode not in (None, 'f2')
            or any(
                getattr(config.solver, k) is not None
                for k in ('mom_tol', 'mass_local_tol', 'mass_global_tol')
            )
        ):
            settings = asdict(config.solver)
        _annotate(label, row, record, pair, dims, port, shape, lengths, walls, settings)
        app['extrapolated'] = row['window_match']['runtime'] is False
        from tm1.cpp_interface import _native_properties

        props = (params['prepared']['properties'] if config.is_3d else params['static_properties'])[label]
        direction = port['dir']
        entry = -1 if direction % 2 else 0
        diameter = hx['D_h_' + label]
        if config.is_3d:
            axes = params['prepared']['axes'][label]
            surface = diameter.transpose(
                axes['cross1_real_axis'], axes['stream_real_axis'], axes['cross2_real_axis']
            )[:, entry, :]
            opening = params['prepared']['openings'][label]['inlet']
        else:
            surface = np.take(diameter, entry, axis=direction // 2)
            opening = params['boundary_openings'][label]['in_geom_frac']
        re = _native_properties.reynolds(props['rho'], speed, surface[opening > 0], props['mu'])
        _predict_window(label, row, 'nu_re', re)
        if fluid == 'co2':
            from tm1.physical_models.design_fluids import fluid_props

            _predict_window(label, row, 'nu_pr', fluid_props(fluid, inlet.T_in_K, inlet.P_in_Pa).Pr)
    _seal(record)


def _thermal(basis, nu):
    fluid, topology = basis['fluid'], basis['topology']
    applied = fluid == 'sco2'
    return dict(
        base_model=fluid,
        mode='experimental' if applied else 'correlation',
        alpha_applied=applied,
        applied=applied,
        alpha=nu['alpha_' + topology[0]] if applied else None,
        parameter_version=basis['Nu_version'] if applied else None,
        floor_rule='alpha_before_floor'
        if applied
        else 'multiplier_after_floor'
        if fluid == 'co2'
        else 'native',
    )


def _annotate(label, row, record, pair, dims, port, shape, lengths, walls, settings):
    fluid, topology = row['fluid'], row['topology']
    speed, source, role = row['resolved_u_mps'], row['source_fluid'], row['role']
    reasons, applied = row['reasons'], row['thermal']['applied']
    layout = record['layout']
    continuous = layout != 'uniform'
    tol = _HX['geometry_absolute_tolerance_mm']
    off = (abs(lengths - _HX['geometry_mm'][0]) > tol) | (abs(walls - _HX['geometry_mm'][1]) > tol)
    specimen = _DF['air_specimen']
    ll, tt = specimen['L_nodes_mm'], specimen['t_nodes_mm']
    clamp = off & ((lengths < ll[0]) | (lengths > ll[-1]) | (walls < tt[0]) | (walls > tt[-1]))

    def mark(code, observed, reference=None, unit='-', mask=None, target='drag'):
        sample = None if mask is None else int(np.argmax(mask))
        reasons.append(
            _reason(label, code, observed, reference, unit, 1 if mask is None else mask.sum(), sample, target)
        )

    for kind in ('calibration', 'runtime', 'application'):
        key = kind + '_u_mps'
        bounds = row[key] = _HX[key][fluid][topology] if fluid != 'co2' else None
        u_tol = _HX['velocity_absolute_tolerance_mps']
        row['window_match'][kind] = (
            None if bounds is None else bounds[0] - u_tol <= speed <= bounds[1] + u_tol
        )
    if row['window_match']['calibration'] is False:
        mark(
            'velocity',
            dict(
                value=speed,
                direction='low' if speed < row['calibration_u_mps'][0] else 'high',
                outside_application=not row['window_match']['application'],
            ),
            row['calibration_u_mps'],
            'm/s',
        )
    if off.any():
        ranges = [[float(a.min()), float(a.max())] for a in (lengths, walls)]
        mark('geometry', ranges, _HX['geometry_mm'], 'mm', off)
        if fluid == 'air' and clamp.any():
            mark('specimen_clamp', ranges, [ll, tt], 'mm', clamp)
    if any(
        a is None or not math.isclose(a, b, rel_tol=_SPEC['size_rtol']) for a, b in zip(dims, _HX['domain_m'])
    ):
        mark('size', dims, _HX['domain_m'], 'm')
    if record['delta_levelset']:
        mark('asymmetry', record['delta_levelset'], 0.0)
    if continuous:
        mark('continuous_field', layout, 'uniform')
    if source != fluid:
        mark('fluid_transfer', fluid, source)
    expected = ['sco2', 'sco2'] if source == 'sco2' else ['air', 'water']
    if pair != expected:
        mark('fluid_pair', pair, expected)
    if (label, role) != (('B', 'cold') if source == 'water' else ('A', 'hot')):
        mark('side_role', [label, role], ['B', 'cold'] if source == 'water' else ['A', 'hot'])
    if not _ports_match(port, dims, source == 'water' or (source == 'sco2' and role == 'cold')):
        mark('port', port, 'partial' if role == 'cold' else 'straight')
    if topology == 'Diamond' and applied:
        mark('topology_transfer', topology, 'Gyroid', target='thermal')
    if record['dimension'] == 2:
        mark('dimension', 2, 3)
    ref = None if (source == 'air' and topology == 'Diamond') or fluid == 'co2' else _SPEC['grid'].get(source)
    if ref is None or list(shape) != ref:
        mark('grid', list(shape), ref, 'cells')
    if settings is not None:
        mark('solver_settings', settings, 'variable-property strict')
    mark('measurement_unverified', None, 'approved campaign record')


def _predict_window(label, row, code, values, stage='inlet-preflight'):
    from tm1.physical_models.tpms_calc import nu_re_window
    from tm1.physical_models.co2_correlations import coefficients

    limits = nu_re_window(row['fluid']) if code == 'nu_re' else coefficients()['bounds']['Pr']
    sample = np.asarray(values)
    outside = (sample < limits[0]) | (sample > limits[1])
    if outside.any():
        row['reasons'].append(
            _reason(
                label,
                code,
                dict(stage=stage, minimum=float(sample.min()), maximum=float(sample.max())),
                list(limits),
                count=outside.sum(),
                sample=int(np.argmax(outside)),
                target='thermal',
            )
        )


def quick_evidence(params, shape, passes):
    """Describe the inlet D-F estimate and the state of each thermal pass."""
    op = params['operating_point']
    pair = [op['hot_fluid'], op['cold_fluid']]
    dims = [params['Lx'], params['s'], params['height']]
    record = dict(
        version=_VERSION,
        policy_id=POLICY,
        dimension=3,
        layout='uniform',
        geometry_model=_SPEC['geometry_model'],
        formula_version=_SPEC['formula_version'],
        resources_sha256=resources_sha256(),
        stage='screening',
        sides={},
        delta_levelset=0.0,
        approximation='plug_ltne_analytic_dp_v1',
        property_model=params['prop_model'],
    )
    for j, label in enumerate('AB'):
        app = params['drag_basis']['sides'][label]
        basis = mutable_data(app['drag_basis'])
        direction = 0 if j == 0 else 2 if params['arrangement'] == 'cross' else 1
        width = dims[0 if direction == 2 else 1]
        port = dict(dir=direction, in_w=width, out_w=width, in_ctr=width / 2, out_ctr=width / 2)
        thermal = _thermal(basis, params['sco2_nu'])
        thermal['passes'] = [step['sides'][label] for step in passes]
        row = record['sides'][label] = dict(
            fluid=pair[j],
            role='cold' if j else 'hot',
            topology=params['topology'],
            resolved_u_mps=passes[0]['sides'][label]['u_mps'],
            mass_flow_basis='total',
            prescribed_mass_kg_s=op['mdot_c' if j else 'mdot_h'],
            source_fluid=basis['source_fluid'],
            drag=dict(
                mode='experimental',
                campaign=basis['campaign'],
                scope=app['scope'],
                transfer_law=basis['transfer_law'],
                sK=1.0,
                sF_mode='scalar',
                sF_or_range=app['scale_F'],
                field_shape=[],
                order='C-physical',
                field_sha256=None,
                applied_at='inlet_analytic',
                pressure_multiplier_applied=False,
            ),
            thermal=thermal,
            drag_basis=basis,
            measured_match=False,
            campaign_record_id=None,
            window_match={},
            reasons=[],
        )
        _annotate(
            label,
            row,
            record,
            pair,
            dims,
            port,
            shape,
            np.asarray(params['L_cell_mm']),
            np.asarray(params['t_wall_mm']),
            record['approximation'],
        )
        _predict_window(label, row, 'nu_re', [v['Re'] for v in thermal['passes']], 'screening')
        if pair[j] == 'co2':
            _predict_window(label, row, 'nu_pr', [v['Pr'] for v in thermal['passes']], 'screening')
    return _seal(record)


def _verify_seal(record):
    check = mutable_data(record)
    stamp = check['overall'].pop('evidence_sha256')
    has_index = measurement_index_available()
    sides = check.get('sides')
    if (
        _digest(check) != stamp
        or check['version'] != _VERSION
        or check['policy_id'] != POLICY
        or check['resources_sha256'] not in accepted_resources_sha256()
        or check['formula_version'] != _SPEC['formula_version']
        or check['geometry_model'] != _SPEC['geometry_model']
        or check['overall']['status'] != 'extrapolated'
        or not isinstance(sides, Mapping)
        or set(sides) != {'A', 'B'}
        or any(
            not isinstance(sides[s], Mapping)
            or ('drag_basis' in sides[s] and sides[s]['drag_basis']['resources_sha256'] != check['resources_sha256'])
            or (not has_index and (sides[s].get('measured_match') is not False or sides[s].get('campaign_record_id') is not None))
            for s in 'AB'
        )
    ):
        raise ValueError('invalid desktop HX calibration evidence')


def validate_fields(params, fields, shape, *, descriptors=False, df_meta=None):
    record = params['calibration_evidence']
    _verify_seal(record)
    if (
        params.get(POLICY) is not True
        or params['df_mode'] != 'experimental'
        or params['sco2_nu'] != asdict(sco2_effective_nu_config())
        or record['control_sha256'] != _digest(params.get('continuous_field'))
        or any(
            params.get(k)
            for k in (
                'graded_l_study',
                'graded_t_study',
                'graded_lt_sensitivity_study',
                'per_cell_hx_transfer',
                'fixed_port_x_cells',
            )
        )
    ):
        raise ValueError('inconsistent desktop HX policy, Nu version or controls')
    startup = params.get('hx_bootstrap', ())
    if len(startup) != len(record['startup_sha256']) or len(startup) not in (0, 2):
        raise ValueError('missing desktop HX startup data')
    for values, digest in zip(startup, record['startup_sha256'], strict=True):
        if (
            len(values.shape) != 1
            or values.dtype != np.float64
            or (
                isinstance(values, np.ndarray)
                and (_hash_field(values) != digest or not values.flags.c_contiguous)
            )
        ):
            raise ValueError('inconsistent desktop HX startup data')
    continuous = record['layout'] != 'uniform'
    expected = {'forchheimer_scale_' + s for s in 'AB'} if continuous else set()
    if {k for k in fields if k.startswith('forchheimer_scale_')} != expected:
        raise ValueError('inconsistent desktop HX scale layout')
    required = {'sampled_L_mm', 'sampled_t_mm', 'K_m2', 'cF_per_m', 'eps_arr', 'L_field_m', 't_field_m'}
    required |= {kind + '_' + s for kind in ('eps', 'A_0', 'D_h') for s in 'AB'} | expected
    if (
        not required <= record['fields_sha256'].keys()
        or record['dimension'] != len(shape)
        or record['stage'] != 'prepared'
        or record['layout'] not in ('uniform', 'XY', 'XYZ')
        or continuous != bool(params.get('continuous_field'))
        or record['layout'] == 'XYZ'
        and len(shape) != 3
    ):
        raise ValueError('inconsistent desktop HX field inventory')
    for k, digest in record['fields_sha256'].items():
        value = fields[k]
        if descriptors and not isinstance(value, np.ndarray):
            if tuple(value.shape) != tuple(shape) or value.dtype != np.float64:
                raise ValueError('inconsistent desktop HX field descriptor')
            continue
        if (
            not isinstance(value, np.ndarray)
            or value.dtype != np.float64
            or not value.flags.c_contiguous
            or value.shape != tuple(shape)
            or not value.size
            or not np.all(np.isfinite(value) & (value > 0))
            or _hash_field(value) != digest
        ):
            raise ValueError('invalid desktop HX field ' + k)
    if descriptors:
        return
    if not np.allclose(fields['eps_A'] + fields['eps_B'], fields['eps_arr'], rtol=1e-14, atol=0.0):
        raise ValueError('invalid desktop HX pore partition')
    lengths, walls = fields['sampled_L_mm'], fields['sampled_t_mm']
    topology = params['tpms_type']
    k0, f0 = _native_df.fixed(topology, lengths, walls)
    if not np.array_equal(k0, fields['K_m2']) or not np.array_equal(f0, fields['cF_per_m']):
        raise ValueError('desktop HX raw D-F table mismatch')
    for side in 'AB':
        row = record['sides'][side]
        fluid = params[('fluid_type_' if len(shape) == 3 else 'fluid_') + side]
        basis = dict(drag_basis(topology, fluid, side), resources_sha256=record['resources_sha256'])
        app = params['df_application'][side]
        if (
            dict(row['drag_basis']) != basis
            or dict(app['drag_basis']) != basis
            or app['campaign'] != basis['campaign']
            or app['scale_K'] != 1.0
            or app['pressure_multiplier_applied'] is not False
            or row['resolved_u_mps'] != params['u_' + side]
            or app['transfer_policy'] != POLICY
            or row['measured_match'] is not False
            or app['scale_F_mode'] != row['drag']['sF_mode']
            or df_meta is not None
            and any(
                df_meta[side].get(k) != v
                for k, v in app.items()
                if k not in ('applied_K', 'applied_cF', 'base_K', 'base_cF')
            )
        ):
            raise ValueError('desktop HX source mismatch on ' + side)
        sf = _native_df.resolve_hx_v1(topology, fluid, lengths, walls)
        if continuous:
            if (
                app['scale_F'] != 1.0
                or app['scale_F_mode'] != 'field'
                or not np.array_equal(sf, fields['forchheimer_scale_' + side])
                or app['scale_F_sha256'] != _hash_field(sf)
                or row['drag']['field_sha256'] != app['scale_F_sha256']
            ):
                raise ValueError('desktop HX scale field mismatch')
        elif app['scale_F_mode'] != 'scalar' or not np.all(sf == app['scale_F']):
            raise ValueError('desktop HX scalar mismatch')
        if df_meta is not None:
            for key, value in (('base_K', k0), ('base_cF', f0), ('applied_K', k0), ('applied_cF', f0 * sf)):
                summary = df_meta[side][key]
                bounds = (
                    (summary['min'], summary['max']) if isinstance(summary, Mapping) else (summary, summary)
                )
                if bounds != (value.min(), value.max()):
                    raise ValueError('incorrect applied desktop HX drag summary')
        if len(shape) == 2:
            flow = params['flow_inputs'][side]
            direction = params['dir_' + side]

            def orient(a):
                return np.ascontiguousarray((a.T if direction < 2 else a)[:, :: -1 if direction % 2 else 1])

            k, f = orient(k0), orient(f0 * sf)
            if continuous:
                if not np.array_equal(k, flow['K_field_m2']) or not np.array_equal(f, flow['cF_field_per_m']):
                    raise ValueError('desktop HX local D-F mismatch')
                kr, fr = _native_df.row_means(k, f)
            else:
                kr, fr = k[0], f[0]
            if (
                flow['metadata'] != app
                or not np.array_equal(kr, flow['K_m2'])
                or not np.array_equal(fr, flow['cF_per_m'])
            ):
                raise ValueError('desktop HX D-F row mismatch')


def validate_snapshot(case):
    params = case.parameters
    selected = case.config_snapshot.get('flags', {}).get(POLICY)
    if not (
        selected
        or params.get(POLICY)
        or 'calibration_evidence' in params
        or 'sampled_L_mm' in case.design_fields
    ):
        return
    if selected is not True or params.get(POLICY) is not True:
        raise ValueError('missing desktop HX policy')
    record = params['calibration_evidence']
    if record['config_sha256'] != _digest(case.config_snapshot):
        raise ValueError('desktop HX configuration mismatch')
    for k, stamp in record['grid_sha256'].items():
        if _hash_field(case.grid[k]) != stamp:
            raise ValueError('desktop HX grid mismatch')
    if case.grid['dimension'] == 2 and params['run_settings']['flags'].get(POLICY) is not True:
        raise ValueError('missing desktop HX plane policy')


def record_solution(metadata):
    params = metadata['parameters']
    if not params.get(POLICY):
        return
    record = mutable_data(params['calibration_evidence'])
    record['stage'] = 'solved'
    ranges = metadata['_native_applicability']
    for label, side in record['sides'].items():
        side['reasons'] = [r for r in side['reasons'] if r['code'] not in ('nu_re', 'nu_pr')]
        events = side['thermal']['range_events'] = []
        side['thermal']['energy_relation'] = metadata['execution_record']['sides'][label]['energy'][
            'relation'
        ]
        for stage in ('inlet', 'final'):
            for row in ranges[stage]:
                if row['side'] != label or row['source'][0] not in ('nu', 'nu_pr'):
                    continue
                count = row['low'] + row['high']
                if count:
                    events.append(
                        dict(
                            stage=stage,
                            model=list(row['source']),
                            low=row['low'],
                            high=row['high'],
                            minimum=row['minimum'],
                            maximum=row['maximum'],
                            bounds=row['bounds'],
                        )
                    )
        for code in ('nu_re', 'nu_pr'):
            rows = [e for e in events if (e['model'][0] == 'nu_pr') == (code == 'nu_pr')]
            if rows:
                actual = [e for e in rows if e['stage'] == 'final']
                sample = (actual or rows)[0]
                side['reasons'].append(
                    _reason(
                        label,
                        code,
                        rows,
                        sample['bounds'],
                        count=sum(e['low'] + e['high'] for e in actual),
                        sample=sample['minimum' if sample['low'] else 'maximum'][1],
                        target='thermal',
                    )
                )
    metadata['calibration_evidence'] = _seal(record)
    metadata['execution_record'][POLICY] = record['overall']['evidence_sha256']


def verify_solution(metadata):
    params = metadata['parameters']
    record = metadata['calibration_evidence']
    _verify_seal(record)
    _verify_seal(params['calibration_evidence'])
    if (
        params.get(POLICY) is not True
        or params.get('df_mode') != 'experimental'
        or params.get('sco2_nu') != asdict(sco2_effective_nu_config())
        or set(record['sides']) != {'A', 'B'}
    ):
        raise ValueError('missing or inconsistent desktop HX model')
    execution = metadata['execution_record']
    if (
        record['stage'] != 'solved'
        or execution[POLICY] != record['overall']['evidence_sha256']
        or any(
            record[key] != params['calibration_evidence'][key]
            for key in (
                'resources_sha256',
                'config_sha256',
                'control_sha256',
                'grid_sha256',
                'fields_sha256',
                'startup_sha256',
                'layout',
                'dimension',
                'delta_levelset',
            )
        )
    ):
        raise ValueError('desktop HX execution evidence mismatch')
    for label, side in record['sides'].items():
        executed = execution['sides'][label]
        if (
            executed['solved'] is not True
            or executed['fluid'] != side['fluid']
            or executed['energy']['relation'] != side['thermal']['energy_relation']
            or side['drag_basis'] != drag_basis(params['tpms_type'], side['fluid'], label)
            or dict(side['drag_basis']) != dict(params['df_application'][label]['drag_basis'])
            or dict(side['drag_basis']) != dict(metadata['df_metadata'][label]['drag_basis'])
            or side['drag'] != params['calibration_evidence']['sides'][label]['drag']
            or side['resolved_u_mps'] != params['u_' + label]
            or side['thermal']['alpha'] != params['calibration_evidence']['sides'][label]['thermal']['alpha']
            or any(
                params['df_application'][label].get(key) != metadata['df_metadata'][label].get(key)
                for key in (
                    'transfer_policy',
                    'pressure_multiplier_applied',
                    'scale_K',
                    'scale_F',
                    'scale_F_mode',
                    'scale_F_sha256',
                    'campaign',
                    'scope',
                    'extrapolated',
                )
            )
            or side['measured_match'] is not False
        ):
            raise ValueError('desktop HX executed side mismatch')
    return True


def bind_continuation(case, state, checkpoint):
    """Check the prepared model before the driver reads a continuation."""
    stamp = case.parameters['calibration_evidence']['overall']['evidence_sha256']
    if state is not None:
        state = dict(state)
        if state.pop(POLICY, None) != stamp:
            raise ValueError('incompatible desktop HX checkpoint')
    if checkpoint is None:
        return state, None

    def save(native_state):
        return checkpoint({**native_state, POLICY: stamp})

    return state, save
