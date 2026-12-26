"""Build result fixtures without a GUI runtime."""

def _synthetic_results(dimension=3, *, delta_levelset=0.0):
    import numpy as np
    from tm1.data_types.field_result import FieldResult
    from tm1.data_types.metric_spec import MetricSpec
    from tm1.data_types.performance_result import MetricValue, PerformanceResult

    cell = np.arange(24.).reshape(2, 3, 4) if dimension == 3 else np.arange(6.).reshape(2, 3)
    L_m, t_m = .004 + cell * .0001, .0003 + cell * .00001
    grid = dict(dimension=3, axis_order=('x', 'y', 'z'), length_unit='m',
                dx=np.array([.05, .15]), dy=np.array([.01, .03, .06]),
                dz=np.array([.005, .01, .015, .02]))
    native_fields = {name: cell + offset for offset, name in enumerate(
        ('Ta', 'Tb', 'Ts', 'ucA', 'vcA', 'wcA',
         'ucB', 'vcB', 'wcB', 'vmag_A', 'vmag_B', 'h_vA', 'h_vB'))}
    for side, pressure in (('A', 101325.), ('B', 202650.)):
        native_fields['P_f' + side + '_display'] = pressure + cell
        native_fields['P_gauge_' + side] = cell
        native_fields['P_report_' + side] = pressure + cell + 500.
    parameters = dict(L=.2, H=.1, Lz=.05, extrap_reasons=[],
                      tpms_type='Gyroid', dir_A=1, dir_B=4, zone_config=None,
                      static_properties=dict(geometry=dict(epsilon=.8, D_h=.003, A_0=.01)),
                      fluid_A_cfg=dict(dir=1, in_ctr=.05, in_w=.1, out_ctr=.05, out_w=.1),
                      fluid_B_cfg=dict(dir=4, in_ctr=.16, in_w=.04, out_ctr=.03, out_w=.02,
                                       in_z_ctr=.025, in_z_w=.01, out_z_ctr=.07, out_z_w=.02),
                      prepared=dict(geometry=dict(epsilon=.8, D_h=.003, A_0=.01)))
    if dimension == 2:
        grid.update(dimension=2, axis_order=('x', 'y'))
        del grid['dz']
        parameters['run_settings'] = dict(geometry=dict(tpms='Gyroid', delta_levelset=delta_levelset))
    else:
        parameters['delta_levelset'] = delta_levelset
    native = FieldResult('synthetic-result', 'synthetic-case', 'test', grid=grid,
        fields=native_fields, run_status=dict(execution='completed', converged=True),
        metadata=dict(parameters=parameters,
                      design_fields=dict(L_field_m=L_m, t_field_m=t_m),
                      diagnostics=dict(dir_A=1, dir_B=4, mass_imbalance_rel_A=0., mass_imbalance_rel_B=0.,
                                       Q_A=100., Q_B=-100., energy_imbalance_rel=0.,
                                       Q_richardson_warn=False, residuals_A={}, residuals_B={}),
                      application=dict(coeffs={}, props={}, zones=None), design_mode='uniform',
                      model_metadata={}, df_metadata={}, quantity_basis='total', notices=[]))
    performance = PerformanceResult('synthetic-metrics', native.result_id, {
        name: MetricValue(value, MetricSpec(name, 'W/m' if dimension == 2 and unit == 'W' else unit,
            'pressure_face_v1' if name.startswith('dP') else 'native_boundary_v1'))
        for name, value, unit in (('Q', 100., 'W'), ('Q_A', 100., 'W'), ('Q_B', -100., 'W'),
                                 ('dP_A', 10., 'Pa'), ('dP_B', 20., 'Pa'),
                                 ('T_out_A', 330., 'K'), ('T_out_B', 310., 'K'))})
    return native, performance
