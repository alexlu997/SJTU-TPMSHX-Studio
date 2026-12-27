from __future__ import annotations
import math
from pathlib import Path
import sys
from time import perf_counter

from tm1.run_control.cancellation import CancelledError
from tm1.run_control.module_ports import RunControl
from tm1.run_control.provenance import source_context, study_source
from . import select, sizing
from .defaults import DEFAULT_ARRANGEMENT, DEFAULT_PROP_MODEL, K_STEEL, RHO_S
from .sizing import Design

@study_source()
def run_design(
    cases, *, mode: str = 'auto', arrangement: str = DEFAULT_ARRANGEMENT,
    cell: tuple[str, float, float] | None = None, nodes: dict | None = None,
    refine: bool = False, rho_s: float = RHO_S, k_s: float = K_STEEL, prop_model: str = DEFAULT_PROP_MODEL,
    height: float | None = None, max_span_m: float | None = None, max_length_m: float | None = None,
    df_mode: str = 'cfd_smooth', n_jobs: int | None = 1, control: RunControl | None = None,
    completed: list | None = None, provenance: dict | None = None, progress=None,
) -> tuple[list[Design], Design | None]:
    if provenance is not None:
        provenance.update(source_context())
    if mode not in ('auto', 'fixed'):
        raise ValueError(f'unsupported quick design mode: {mode!r}')
    for name, val in (('height', height), ('max_span_m', max_span_m), ('max_length_m', max_length_m)):
        if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0):
            raise ValueError(f'{name} must be finite and positive')
    if completed:
        raise ValueError('completed must be empty for each design run')
    from .cases import validate_design_cases
    validate_design_cases(cases)
    results, control = ([] if completed is None else completed), (RunControl() if control is None else control)
    common = dict(rho_s=rho_s, k_s=k_s, prop_model=prop_model, height=height, control=control)
    bound_kwargs = {k: v for k, v in (('max_span_m', None if max_span_m is None else float(max_span_m)),
                                      ('max_length_m', None if max_length_m is None else float(max_length_m)),
                                      ('df_mode', None if df_mode == 'cfd_smooth' else df_mode)) if v is not None}
    if mode == 'fixed':
        if cell is None:
            raise ValueError('cell is required in fixed mode')
        control.check_cancelled()
        design = sizing.size_fixed_cell(cases, *cell, arrangement, **common, **bound_kwargs)
        results.append(design)
        if progress:
            progress('screening', 1, 1)
        control.check_cancelled()
        return results, (design if design.feasible else None)

    try:
        control.check_cancelled()
        study_kwargs = dict(bound_kwargs)
        if df_mode != 'cfd_smooth':
            from tm1.preprocess.quick_design import resolve_study_drag_basis
            nd = nodes or select.NODES
            combos = [(topo, l, t) for topo in nd["topo"] for l in nd["l"] for t in nd["t"]]
            study_kwargs['_study_drag_basis'] = resolve_study_drag_basis(cases, combos, df_mode=df_mode)
        if progress:
            study_kwargs['progress'] = progress
        selected, best = select.enumerate_select(cases, arrangement, nodes, n_jobs=n_jobs, completed=results, **common, **study_kwargs)
        if selected is not results:
            results[:] = selected
        if refine and best is not None:
            control.check_cancelled()
            study_kwargs.pop('progress', None)
            if progress:
                progress('refine', len(results), None)
            from . import optimize
            refined = optimize.warm_start_joint(cases, best, arrangement, **common, **study_kwargs)
            if refined is not best and refined.feasible and refined.V < best.V:
                results.append(refined); best = refined
            if progress:
                progress('refined', len(results), None)
        control.check_cancelled()
    except select.SelectionCancelled as exc:
        if exc.results is not results:
            results[:] = exc.results
        raise
    except CancelledError as exc:
        raise select.SelectionCancelled(results) from exc
    return results, best

def _arguments(args):
    cell, nodes = args.get('cell'), args.get('nodes')
    values = dict(mode=args['mode'], arrangement=args['arrangement'],
                  cell=None if cell is None else (cell['topology'], cell['L_cell_mm'], cell['t_wall_mm']),
                  nodes=None if nodes is None else dict(topo=nodes['topologies'], l=nodes['L_cell_mm'], t=nodes['t_wall_mm']),
                  refine=args['refine'], rho_s=args['rho_s_kg_m3'], k_s=args['k_s_W_mK'], prop_model=args['prop_model'],
                  height=args.get('height_m'), n_jobs=args.get('jobs'))
    return {**values, **{k: args[k] for k in ('max_span_m', 'max_length_m', 'df_mode') if args.get(k) is not None}}

def _failure(error):
    return getattr(error, 'diagnostic', None) or dict(
        code='internal.error', message=str(error),
        details=dict(type=type(error).__name__, notes=getattr(error, '__notes__', [])))

def _publish_workbook(path, designs, best, cases, termination_reason, *, verification_3d=None):
    from collections import Counter
    from .report import cid, warning_text, write_xlsx
    if termination_reason == 'cancelled' or (termination_reason == 'failed' and not designs):
        return {}
    if termination_reason == 'failed':
        try:
            write_xlsx(path, designs, partial=True, termination_reason='failed')
        except Exception as err:
            print(f"部分结果导出失败: {err}", file=sys.stderr)
            return {}
        print(f"[partial written] {path} · 失败前 {len(designs)} 个已完成候选，不代表完整搜索最优", file=sys.stderr)
        return dict(workbook=str(path))
    n_total, n_feas, n_det = write_xlsx(path, designs, **({'verification_3d': verification_3d} if verification_3d is not None else {}))
    sheets = '构型汇总 / 算例明细 / 3D 复核对照' if verification_3d is not None else '构型汇总 / 算例明细'
    print(f"[written] {path}  构型 {n_total} (可行 {n_feas}) × 算例 {len(cases)} → 算例明细 {n_det} 行 (sheet: {sheets})")
    if best is not None:
        best_h = getattr(best, "height", 0.0) or best.s
        print(f"best (min-V): {cid(best)}  {best.s*1e3:.1f}×{best_h*1e3:.1f}×{best.Lx*1e3:.1f}mm  V={best.V*1e3:.3f}L  wt={best.weight:.3f}kg")
        if notices := warning_text(best):
            print(notices)
    else:
        detail = '；'.join(f'{r} ({c})' for r, c in Counter(d.reason or '未记录失败原因' for d in designs).items())
        print(f"无可行构型：{detail or '未生成候选构型'}", file=sys.stderr)
    if verification_3d is not None:
        rec_id = verification_3d.get('recommended_config_id')
        print(f"3D 复核结论: {verification_3d.get('recommendation_label_zh', '')}" + (f" ({rec_id})" if rec_id else ''))
    return dict(workbook=str(path))

def _record_options(args):
    return {k: v for k, v in args.items() if k not in ('inline_cases', 'cases_file', 'output_dir', 'workbook_file', 'record_file')}

def _resolve_screening_drag_basis(designs, args) -> tuple[str, bool, str]:
    if not designs:
        return args.get('df_mode') or 'cfd_smooth', False, ''
    effective_modes: list[str] = []
    side_sources: dict[str, set[tuple[str, str, str]]] = {'A': set(), 'B': set()}
    stayed_smooth, stayed_reason = False, ''
    for idx, design in enumerate(designs):
        basis = getattr(design, 'drag_basis', None)
        if basis is None:
            mode = 'cfd_smooth'
        elif isinstance(basis, dict):
            mode = basis.get('effective_df_mode')
            if mode not in ('cfd_smooth', 'experimental'):
                raise ValueError(f"candidate row {idx} has invalid drag_basis.effective_df_mode={mode!r}")
            if basis.get('stayed_smooth'):
                stayed_smooth, stayed_reason = True, stayed_reason or str(basis.get('reason', ''))
            if mode == 'experimental' and isinstance(basis.get('sides'), dict):
                for side in ('A', 'B'):
                    if isinstance(info := basis['sides'].get(side), dict):
                        side_sources[side].add(tuple(str(info.get(k, '')) for k in ('fluid', 'campaign', 'scope')))
        else:
            raise ValueError(f"candidate row {idx} has malformed drag_basis: {type(basis).__name__}")
        if mode not in effective_modes:
            effective_modes.append(mode)
    if len(effective_modes) > 1:
        raise ValueError(f"cannot run 3D verification on a screening record that mixes drag bases across candidates ({', '.join(effective_modes)}); one study must use a single drag basis")
    for side in ('A', 'B'):
        if len(side_sources[side]) > 1:
            labels = ', '.join(f'{f}/{c}/{s}' for f, c, s in sorted(side_sources[side]))
            raise ValueError(f"cannot run 3D verification on a screening record that mixes experimental drag sources on side {side} ([{labels}]); one study must use a single drag basis")
    return effective_modes[0], stayed_smooth, stayed_reason

def _run_verification_3d(designs, cases, args, control, *, artifact_dir=None):
    spec = args.get('verify_3d')
    if not spec or not spec.get('enabled', True):
        return None
    from .verify_3d import DEFAULT_TOP_K, FINE_DP_METRIC_TOL, FINE_METRIC_TOL, verify_candidates_3d
    from tm1.postprocess.research_admission import DEFAULT_MAX_LOW_RE_HEAT_SHARE
    requested_quick = args.get('df_mode') or 'cfd_smooth'
    screening_effective, stayed_smooth, stayed_reason = _resolve_screening_drag_basis(designs, args)
    verify_df_mode = spec.get('df_mode')
    if verify_df_mode is None or verify_df_mode != screening_effective:
        if requested_quick == 'experimental' and stayed_smooth:
            raise ValueError(f"cannot run 3D verification under df_mode='experimental' because Quick Design screening stayed smooth ({stayed_reason}); restrict screening to one experimental drag basis")
        if verify_df_mode is not None:
            raise ValueError(f"cannot run 3D verification with df_mode={verify_df_mode!r} after Quick Design screening used effective df_mode={screening_effective!r}; screening and 3D verification must use the same drag basis")
        verify_df_mode = screening_effective
    defaults = dict(top_k=DEFAULT_TOP_K, port_template='full_open', coarse_grid=None,
                    fine_grid=None, coarse_max_cells=None, fine_max_cells=None, fine_check=True, max_fine_checks=None,
                    fine_metric_tol=FINE_METRIC_TOL, fine_dp_metric_tol=FINE_DP_METRIC_TOL, allow_low_re_corners=False,
                    max_low_re_heat_share=DEFAULT_MAX_LOW_RE_HEAT_SHARE, allow_df_speed_admission=False, allow_calibration_transfer=None)
    if 'selected_index' in spec:
        index = spec['selected_index']
        if type(index) is not int or not 0 <= index < len(designs) or not designs[index].feasible or spec.get('top_k') != 1:
            raise ValueError('Select one feasible screening row.')
        designs = [designs[index]]
    return verify_candidates_3d(designs, cases, df_mode=verify_df_mode, k_s=args['k_s_W_mK'], rho_s=args['rho_s_kg_m3'],
                                control=control, artifact_dir=artifact_dir, **{k: spec.get(k, v) for k, v in defaults.items()})

def _verify_screening(args, directory, control):
    from . import record
    saved = record.read(args['screening_record'])
    if saved['termination_reason'] != 'completed' or saved.get('partial'):
        raise ValueError('3D 复核需要完整的快速设计记录')
    inputs = saved['inputs']
    designs, cases = [record.design(r) for r in saved['rows']], [record.design_case(r) for r in inputs['cases']]
    options = dict(inputs['options'], verify_3d=args['verify_3d'])
    result = _run_verification_3d(designs, cases, options, control, artifact_dir=directory / 'fields')
    control.check_cancelled()
    path = directory / record.FILE_NAME
    record.write(path, cases_file=inputs['cases_file'], cases=cases, options=options, designs=designs,
                 termination_reason='completed', elapsed_s=saved['elapsed_s'], provenance=saved['provenance'], verification_3d=result)
    return dict(state='completed', outputs=dict(record=str(path)), summary={}, error=None)

def full_3d_candidates(cases, template_config, envelopes_m, *, arrangement, control):
    """Keep the cell field and offset. Only vary the three envelope lengths."""
    from tm1.data_types.compute_config import ComputeConfig
    from tm1.preprocess.quick_design import candidate_drag_basis, resolve_study_drag_basis
    from tm1.preprocess.desktop_hx import _digest
    fixed = ComputeConfig.from_dict(template_config)
    if not fixed.is_3d or not fixed.flags.desktop_hx_v1 or not envelopes_m:
        raise ValueError('full_3d requires an explicit 3D desktop HX template and candidate envelopes')
    ge = fixed.geometry
    cell = (ge.tpms, ge.L_cell_mm, ge.t_wall_mm)
    study = resolve_study_drag_basis(cases, [cell], df_mode='experimental')
    if study.get('policy_id') != 'desktop_hx_v1':
        raise ValueError('full_3d requires desktop HX conditions')
    designs = []
    seen_envelopes = set()
    for lengths in envelopes_m:
        control.check_cancelled()
        if len(lengths) != 3 or not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in lengths):
            raise ValueError('full_3d requires three positive finite envelope lengths in m')
        length, span, height = (float(v) for v in lengths)
        key = (length, span, height)
        if key in seen_envelopes:
            raise ValueError('full_3d requires unique candidate envelopes')
        seen_envelopes.add(key)
        candidate = Design(True, *cell, span, length, arrangement, math.prod(key), height=height)
        candidate.fixed_template = fixed.to_dict()
        candidate.drag_basis = candidate_drag_basis(cases, *cell, study, field=fixed.zones.enabled)
        candidate.drag_basis.update(evaluation='full_3d', template_sha256=_digest(candidate.fixed_template))
        designs.append(candidate)
    return designs


def search(args, context):
    from . import record
    from .cases import load_cases
    started, control, output_dir = perf_counter(), context.control, args.get('output_dir')
    designs, provenance, cases, best, verification, state, error = [], {}, None, None, None, 'completed', None
    if output_dir is not None:
        directory = Path(output_dir).resolve()
        try:
            directory.mkdir(parents=True)
        except FileExistsError as exists:
            context.cause = exists
            return dict(state='failed', outputs={}, summary={}, error=dict(code='job.output_exists', message=str(exists), details={}))
    try:
        control.check_cancelled()
        if 'screening_record' in args:
            return _verify_screening(args, directory, control)
        if output_dir is None and (rf := args.get('record_file')) is not None and Path(rf).name != record.FILE_NAME:
            raise ValueError(f'record_file filename must be {record.FILE_NAME!r} so records.read_record can open it (got {Path(rf).name!r})')
        callbacks = {}
        if 'inline_cases' in args:
            cases = [record.design_case(row) for row in args['inline_cases']]
            if not cases or len({c.case for c in cases}) != len(cases):
                raise ValueError('Supply unique conditions.')
            callbacks['progress'] = lambda stage, done, budget: context.emit(
                'update', dict(stage=stage, n_evaluated=done, design_budget=budget, conditions_total=len(cases)))
        else:
            cases = load_cases(args['cases_file'])
        if (spec := args.get('verify_3d')) and spec.get('enabled', True):
            req_quick, req_verify = args.get('df_mode') or 'cfd_smooth', spec.get('df_mode')
            if req_verify is not None and req_verify != req_quick:
                raise ValueError(f"cannot pair Quick Design df_mode={req_quick!r} with verify_3d.df_mode={req_verify!r}; screening and 3D verification must use the same drag basis")
            from .verify_3d import _validate_unique_case_ids
            _validate_unique_case_ids(cases)
        control.check_cancelled()
        if args.get('evaluation') == 'full_3d':
            designs = full_3d_candidates(cases, args['template_config'], args['envelopes_m'],
                                         arrangement=args['arrangement'], control=control)
            spec = dict(args.get('verify_3d') or {}, enabled=True, top_k=len(designs), df_mode='experimental')
            if 'selected_index' in spec or args.get('refine'):
                raise ValueError('full_3d evaluates all supplied envelopes without L/t refinement')
            from .verify_3d import fixed_port_template, normalize_port_template
            ports = spec.get('port_template', args.get('port_template'))
            spec['port_template'] = (normalize_port_template(ports) if ports is not None else
                                     fixed_port_template(designs[0].fixed_template))
            for candidate in designs:
                candidate.drag_basis['port_template'] = spec['port_template']
            verification = _run_verification_3d(designs, cases, dict(args, verify_3d=spec), control,
                artifact_dir=directory / 'fields' if output_dir else None)
            for item in verification['candidates']:
                candidate = next(d for d in designs if (d.Lx, d.s, d.height) ==
                                 (item['Lx_m'], item['s_m'], item['height_m']))
                candidate.feasible = item['coarse_summary']['exploration_eligible']
                candidate.weight = item['weight_kg']
                values = [row.get('metrics') or {} for row in item['coarse_conditions']]
                for attr, key in (('dP_hot_max','dP_hot_frac'), ('dP_cold_max','dP_cold_frac'),
                                  ('T_out_hot_max','T_out_hot_K')):
                    setattr(candidate, attr, max((v[key] for v in values if v.get(key) is not None),default=None))
                candidate.Re_hot_max = candidate.Re_cold_max = None
            best = min((d for d in designs if d.feasible), key=lambda d: d.V, default=None)
        else:
            if args.get('evaluation', 'quick') != 'quick' or 'template_config' in args:
                raise ValueError('use evaluation=full_3d to preserve a field or offset')
            designs, best = run_design(cases, **_arguments(args), control=control, completed=designs, provenance=provenance, **callbacks)
            verification = _run_verification_3d(designs, cases, args, control)
    except CancelledError as stopped:
        context.cause, state = stopped, 'cancelled'
    except Exception as failure:
        context.cause, state, error = failure, 'failed', _failure(failure)
    outputs = {}
    if cases is not None:
        source = provenance or dict(status='not_recorded', reason='the search stopped before it took its source snapshot')
        def _save(p: Path):
            record.write(p, cases_file=args['cases_file'], cases=cases, options=_record_options(args), designs=designs,
                         termination_reason=state, elapsed_s=perf_counter() - started, provenance=source, verification_3d=verification)
        if output_dir is None:
            outputs = _publish_workbook(args['workbook_file'], designs, best, cases, state, verification_3d=verification)
            if (rf := args.get('record_file')) is not None and state != 'cancelled':
                rec_path = Path(rf); rec_path.parent.mkdir(parents=True, exist_ok=True); _save(rec_path)
                outputs['record'] = str(rec_path)
        else:
            path = directory / record.FILE_NAME; _save(path); outputs = dict(record=str(path))
    return dict(state=state, outputs=outputs, summary={}, error=error)
