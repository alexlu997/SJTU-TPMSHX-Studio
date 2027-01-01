import json
import math

from tm1.file_io.text_file import read_json, write_text
from .sizing import Design

FORMAT = 'quick_design_record_v1'
FILE_NAME = 'quick_design.json'

_CANDIDATE = {
    'topo': 'topology', 'l': 'L_cell_mm', 't': 't_wall_mm', 'arrangement': 'arrangement',
    'feasible': 'feasible', 's': 's_m', 'Lx': 'Lx_m', 'height': 'height_m', 'V': 'V_m3',
    'weight': 'weight_kg', 'dP_hot_max': 'dP_hot_max_frac', 'dP_cold_max': 'dP_cold_max_frac',
    'T_out_hot_max': 'T_out_hot_max_K', 'Re_hot_max': 'Re_hot_max', 'Re_cold_max': 'Re_cold_max',
    'reason': 'reason', 'code': 'code', 'details': 'details', 'validity': 'validity', 'percase': 'percase'}
_CANDIDATE_FLOATS = {'l', 't', 's', 'Lx', 'height', 'V', 'weight', 'dP_hot_max', 'dP_cold_max',
                     'T_out_hot_max', 'Re_hot_max', 'Re_cold_max'}

SCREENING_METRIC_UNITS = {
    'weight_kg': 'kg', 'dP_hot_max_frac': '1', 'dP_cold_max_frac': '1',
    'T_out_hot_max_K': 'K', 'Re_hot_max': '1', 'Re_cold_max': '1',
}

_CONDITION = {
    'case': 'case', 'hot_fluid': 'hot_fluid', 'cold_fluid': 'cold_fluid',
    'T_air_out': 'T_out_hot_K', 'T_cold_out': 'T_out_cold_K', 'Q_W': 'Q_W', 'Q_cold_W': 'Q_cold_W',
    'dP_hot_frac': 'dP_hot_frac', 'dP_hot_pa': 'dP_hot_Pa', 'dP_cold_frac': 'dP_cold_frac',
    'dP_cold_pa': 'dP_cold_Pa', 'Re_hot': 'Re_hot', 'Re_cold': 'Re_cold',
    'energy_imbalance_rel': 'energy_imbalance_rel', 'energy_imbalance_status': 'energy_imbalance_status',
    'energy_imbalance_reason': 'energy_imbalance_reason', 'warnings': 'warnings', 'run_status': 'run_status',
    'acceptance_reasons': 'acceptance_reasons', 'acceptance_records': 'acceptance_records',
    'warning_records': 'warning_records'}
_CONDITION_FLOATS = {'T_air_out', 'T_cold_out', 'Q_W', 'Q_cold_W', 'dP_hot_frac', 'dP_hot_pa',
                     'dP_cold_frac', 'dP_cold_pa', 'Re_hot', 'Re_cold', 'energy_imbalance_rel'}
_RECORDS = {'details', 'acceptance_records', 'warning_records'}

_CASE = {
    'case': 'case', 'hot_fluid': 'hot_fluid', 'T_in_h': 'T_in_hot_K', 'P_in_h': 'P_in_hot_Pa',
    'mdot_h': 'mdot_hot_kg_s', 'cold_fluid': 'cold_fluid', 'T_in_c': 'T_in_cold_K', 'P_in_c': 'P_in_cold_Pa',
    'mdot_c': 'mdot_cold_kg_s', 'Q': 'Q_W', 'dT': 'dT_hot_K', 'dPlim_h': 'dP_hot_limit_frac',
    'dPlim_c': 'dP_cold_limit_frac'}
_NONFINITE = {'NaN': math.nan, 'Infinity': math.inf, '-Infinity': -math.inf}

def _float(value):
    if isinstance(value, float) and not math.isfinite(value):
        return 'NaN' if math.isnan(value) else 'Infinity' if value > 0 else '-Infinity'
    return value

def _read_float(value):
    return _NONFINITE[value] if isinstance(value, str) else value

def _tuples(value):
    if isinstance(value, dict):
        return {key: _tuples(item) for key, item in value.items()}
    if isinstance(value, list):
        return tuple(_tuples(item) for item in value)
    return value

def _run_status(status, convert):
    passes = status.get('passes')
    if passes is None:
        return dict(status)
    return dict(status, passes=[dict(item, residual=convert(item['residual'])) for item in passes])

def _condition(row):
    values = {}
    for key, value in row.items():
        if key in _CONDITION_FLOATS:
            value = _float(value)
        elif key == 'run_status':
            value = _run_status(value, _float)
        values[_CONDITION[key]] = value
    return values

def _read_condition(row):
    names = {name: key for key, name in _CONDITION.items()}
    values = {}
    for name, value in row.items():
        key = names[name]
        if key in _CONDITION_FLOATS:
            value = _read_float(value)
        elif key == 'run_status':
            value = _run_status(value, _read_float)
        elif key in _RECORDS:
            value = _tuples(value)
        values[key] = value
    return values

def candidate_row(design):
    row = {}
    for key, name in _CANDIDATE.items():
        value = getattr(design, key)
        if key in _CANDIDATE_FLOATS:
            value = _float(value)
        elif key == 'percase':
            value = [_condition(item) for item in value]
        row[name] = value
    if getattr(design, 'drag_basis', None) is not None:
        row['drag_basis'] = design.drag_basis
    if hasattr(design, 'fixed_template'):
        row.update(evaluation='full_3d', fixed_template=design.fixed_template)
    return row

def design(row):
    values = {}
    for key, name in _CANDIDATE.items():
        value = row[name]
        if key in _CANDIDATE_FLOATS:
            value = _read_float(value)
        elif key == 'percase':
            value = [_read_condition(item) for item in value]
        elif key == 'details':
            value = _tuples(value)
        values[key] = value
    out = Design(**values)
    if 'drag_basis' in row:
        out.drag_basis = row['drag_basis']
    if row.get('evaluation') == 'full_3d':
        out.fixed_template = row['fixed_template']
    return out

def case_row(case):
    row = {name: _float(getattr(case, key)) for key, name in _CASE.items()}
    if getattr(case, 'desktop_hx_v1', False):
        from tm1.preprocess.desktop_hx import resources_sha256
        row.update(desktop_hx_v1=True, resources_sha256=resources_sha256())
    return row

def design_case(row):
    from .cases import DesignCase
    if row.get('desktop_hx_v1'):
        from tm1.preprocess.desktop_hx import accepted_resources_sha256
        if row.get('resources_sha256') not in accepted_resources_sha256():
            raise ValueError('missing or different desktop HX resources')
    return DesignCase(desktop_hx_v1=row.get('desktop_hx_v1', False), **{key: _read_float(row[name]) if key not in ('hot_fluid', 'cold_fluid') else row[name]
                         for key, name in _CASE.items()})

def write(path, *, cases_file, cases, options, designs, termination_reason, elapsed_s, provenance,
          verification_3d=None):
    value = dict(
        format=FORMAT,
        inputs=dict(cases_file=cases_file, cases=[case_row(case) for case in cases], options=options),
        termination_reason=termination_reason, partial=termination_reason != 'completed',
        elapsed_s=elapsed_s, provenance=provenance, physical_validation='not_established', screening=True,
        rows=[candidate_row(item) for item in designs])
    if options.get('evaluation') == 'full_3d':
        value.update(screening=False, evaluation='full_3d')
    if verification_3d is not None:
        value['verification_3d'] = verification_3d
    write_text(path, json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n')

def read(path):
    value = read_json(path)
    if value.get('format') != FORMAT:
        raise ValueError(f'unsupported Quick Design record format: {value.get("format")!r}')
    cases_raw = value.get('inputs', {}).get('cases', ())
    if (any(row.get('desktop_hx_v1') or 'resources_sha256' in row for row in cases_raw) or
            any((row.get('drag_basis') or {}).get('policy_id') == 'desktop_hx_v1' for row in value.get('rows', ()))):
        from .verify_3d import check_screening_basis
        from tm1.preprocess.desktop_hx import _verify_seal
        from tm1.postprocess.verification_policy import validate_desktop_eligibility
        if not cases_raw or not all(row.get('desktop_hx_v1') is True for row in cases_raw):
            raise ValueError('missing desktop HX Quick Design policy')
        cases = [design_case(row) for row in cases_raw]
        for row in value['rows']:
            check_screening_basis(design(row), cases)
            for item in row['percase']:
                status = item.get('run_status', {})
                if status.get('converged'):
                    evidence = status['calibration_evidence']
                    _verify_seal(evidence)
                    expected = row['drag_basis']['conditions'][str(item['case'])]
                    if any(evidence['sides'][s]['drag_basis'] != expected[s]['drag_basis'] for s in 'AB'):
                        raise ValueError('inconsistent Quick Design execution basis')
        for candidate in (value.get('verification_3d') or {}).get('candidates', ()):
            for stage in ('coarse_conditions','fine_conditions'):
                for item in candidate[stage]:
                    if item['status'] == 'completed':
                        config = dict(geometry=dict(tpms=candidate['topology'],delta_levelset=item['delta_levelset']),
                                      fluid_A=dict(type=item['hot_fluid']),fluid_B=dict(type=item['cold_fluid']))
                        validate_desktop_eligibility(item['eligibility'],config)
    if 'verification_3d' in value:
        v = value['verification_3d']
        if not isinstance(v, dict) or v.get('format') != 'quick_design_verify_3d_v1':
            raise ValueError(
                f'unsupported Quick Design 3D verification format: '
                f'{None if not isinstance(v, dict) else v.get("format")!r}'
            )
    return value

def case_limits(record):
    return [dict(case=row['case'], dPlim_h=_read_float(row['dP_hot_limit_frac']),
                 dPlim_c=_read_float(row['dP_cold_limit_frac'])) for row in record['inputs']['cases']]
