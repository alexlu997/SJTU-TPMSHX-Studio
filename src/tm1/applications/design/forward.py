from dataclasses import dataclass, field
from uuid import uuid4
from tm1.run_control.module_ports import RunControl
from tm1.data_types.portable_data import mutable_data
from tm1.data_types.performance_result import MetricValue
from tm1.run_control.diagnostics import record_value
from tm1.run_control.run_warnings import record_warning
from tm1.model_configs.model_parameters import load_quick_design_parameters

_QUICK_PARAMETERS = load_quick_design_parameters()
K_STEEL = _QUICK_PARAMETERS['k_s']
LTNE_TOL = _QUICK_PARAMETERS['tol']
from tm1.cpp_interface import _native_flow

@dataclass
class ForwardResult:
    T_out_hot: float; T_out_cold: float
    Q_hot: float; Q_cold: float
    dP_hot_frac: float; dP_cold_frac: float
    Re_hot: float; Re_cold: float
    fields: tuple | None = field(default=None, repr=False)  # (Ta,Tb,Ts) 供 warm-start

    run_status: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    energy_imbalance: MetricValue | None = None
    diagnostic_records: tuple = ()
    drag_basis: dict | None = None

def forward(case, topo: str, l: float, t: float, s: float, Lx: float,
            arrangement: str = "cross", init=None, k_s: float = K_STEEL,
            prop_model: str = "const", tol: float = LTNE_TOL,
            height=None, *, df_mode: str = "cfd_smooth",
            control: RunControl | None = None) -> ForwardResult:
    from tm1.preprocess.api import prepare_quick_design
    from tm1.solvers.api import run_case
    from tm1.postprocess.api import evaluate
    control = control or RunControl()
    control.check_cancelled()
    prep_kwargs = dict(init=init, k_s=k_s, prop_model=prop_model, tol=tol, height=height)
    if df_mode != "cfd_smooth":
        prep_kwargs["df_mode"] = df_mode
    prepared = prepare_quick_design(
        case, topo, l, t, s, Lx, arrangement, case_id=str(uuid4()), **prep_kwargs)
    try:
        result = run_case(prepared, control=control)
    except ValueError as exc:
        if not getattr(case, 'desktop_hx_v1', False) or 'requires full_3d for this mean state' not in str(exc):
            raise
        return _full_mean_candidate(case, topo, l, t, s, Lx, height, arrangement, k_s, control)
    performance = evaluate(result)
    names = ('T_out_A', 'T_out_B', 'Q', 'Q_cold', 'dP_A', 'dP_B', 'Re_A', 'Re_B')
    values = []
    for name in names:
        metric = performance.metrics[name]
        if metric.status != 'available':
            raise ValueError(f'quick-design {name}: {metric.status}: {metric.reason}')
        values.append(metric.value)
    values[4] = _native_flow.relative_pressure(values[4], case.P_in_h)
    values[5] = _native_flow.relative_pressure(values[5], case.P_in_c)
    messages = list(result.metadata['diagnostics']['warnings_list'])
    for message in messages:
        record_warning(('quick-design', message), message)
    return ForwardResult(*values, fields=tuple(result.fields[name] for name in ('Ta', 'Tb', 'Ts')),
                         run_status=mutable_data(result.run_status), warnings=messages,
                         energy_imbalance=performance.metrics.get('energy_imbalance_rel'),
                         diagnostic_records=record_value((*prepared.metadata['diagnostic_records'],
                                                          *result.metadata['diagnostic_records'])),
                         drag_basis=mutable_data(prepared.parameters['drag_basis']) if 'drag_basis' in prepared.parameters else None)


def _full_mean_candidate(case, topo, length, wall, span, lx, height, arrangement, k_s, control):
    from .sizing import Design, design_geometry
    from .verify_3d import build_3d_config, select_verification_grids
    from tm1.preprocess.api import prepare_fixed_mass_flow_case
    from tm1.solvers.api import run_case
    from tm1.postprocess.api import evaluate

    message = '平均状态物性区间未获确认，已改用完整三维求解，耗时增加。'
    record_warning(('quick-design', message),message)
    design = Design(True,topo,length,wall,span,lx,arrangement,height=height or span)
    dh = design_geometry([case],topo,length,wall,k_s)['D_h']
    grid = select_verification_grids(lx,span,design.height,dh,port_template_kind='full_open',
                                     require_fine=False)['coarse_grid']
    cfg = build_3d_config(design, case, grid=grid, df_mode='experimental', k_s=k_s)
    prepared = prepare_fixed_mass_flow_case(cfg,mass_flow_A_kg_s=case.mdot_h,mass_flow_B_kg_s=case.mdot_c,
                                            case_id=str(uuid4()))
    result = run_case(prepared,control)
    performance = evaluate(result)
    if performance.qualification.get('exploratory_scorable') is not True:
        raise ValueError('full_3d mean-state evaluation failed physical or numerical checks')
    m = performance.metrics
    status = dict(evaluation='full_3d', grid=list(grid), converged=True, physical_validation='not_established',
                  calibration_evidence=mutable_data(result.metadata['calibration_evidence']))
    return ForwardResult(m['T_out_A'].value,m['T_out_B'].value,m['Q'].value,-m['Q_B'].value,
                         m['dP_A'].value/case.P_in_h,m['dP_B'].value/case.P_in_c,
                         m['Re_A'].value,m['Re_B'].value,run_status=status,warnings=[message],
                         energy_imbalance=m['energy_imbalance_rel'],
                         drag_basis=mutable_data(result.metadata['df_metadata']))
