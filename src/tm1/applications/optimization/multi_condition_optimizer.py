from copy import deepcopy
from dataclasses import asdict, replace
from importlib import import_module
import json
import re
from pathlib import Path
from time import perf_counter

import numpy as np
from scipy import __version__ as scipy_version
from scipy.stats import qmc

from tm1.applications.optimization import field_smoothness as gradients
from tm1.applications.optimization.mass_design import (
    _LIMIT_METRICS, checked_performance, constraint_keys, mass_lower_bound, mass_observation, model_observation,
    validate_mass_requirements,
)
from tm1.applications.optimization.multi_condition import (
    DEFAULT_MAX_LOW_RE_HEAT_SHARE, _batch_outcome, _check_saved_condition, _condition_metrics, _validate_condition_field,
    check_saved_batch_inputs, condition_worker_count, evaluate_compact_condition_batch,
    research_admission_settings, saved_condition_config, validate_inlet_temperatures,
)
from tm1.applications.optimization.selection_evidence import (
    check_front_indices,
    validate_continuous_selection as validate_continuous_selection,
)
from tm1.data_types.compute_config import ComputeConfig, ZoneInputConfig
from tm1.data_types.portable_data import mutable_data
from tm1.file_io.file_snapshot import copy_verified_tree, snapshot_manifest
from tm1.file_io.text_file import read_json, write_text
from tm1.physical_models.continuous_field import decision_bounds, decision_dim
from tm1.run_control.cancellation import CancelledError
from tm1.run_control.logutil import get_logger
from tm1.run_control.module_ports import RunControl
from tm1.run_control.paused_run import PausedRun

_log = get_logger(__name__)
_FIXED_SETTINGS = ('method', 'n_init', 'n_iter', 'q_batch', 'seed', 'field_spec')

def _require(cond: bool, msg: str, err_cls=ValueError) -> None:
    if not cond: raise err_cls(msg)
def _write_json(path: Path, data) -> None: write_text(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + '\n')
def _valid_proposals(v: np.ndarray, q: int, lo: np.ndarray, hi: np.ndarray) -> bool:
    return bool(v.shape == (q, len(lo)) and np.isfinite(v).all() and not np.any(v < lo) and not np.any(v > hi))
def _compute_ref_point(v: np.ndarray) -> np.ndarray: return v.min(axis=0) - .1 * np.maximum(np.ptp(v, axis=0), [1., .01])
def _batch_failure_kind(batch): return next((r['failure_kind'] for r in batch.get('conditions', ()) if r.get('failure_kind')), 'other')
def _bo_versions(): return {n: import_module(n).__version__ for n in ('torch', 'botorch', 'gpytorch')}

def _pareto_mask_max(Y: np.ndarray, *, valid=None) -> np.ndarray:
    mask = np.isfinite(Y).all(axis=1)
    if valid is not None: mask &= valid
    if (idx := np.flatnonzero(mask)).size > 1:
        v = Y[idx]
        mask[idx[(np.all(v[:, None, :] >= v[None, :, :], axis=2) & np.any(v[:, None, :] > v[None, :, :], axis=2)).any(axis=0)]] = False
    return mask


def _continuous_front(rows, values, *, constrained):
    valid = np.all(values[:, 1:] <= 0, axis=1) if constrained else None
    mask = _pareto_mask_max(values[:, :1] if constrained else values, valid=valid)
    indices = [r['index'] for r, keep in zip(rows, mask, strict=True) if keep]
    return indices, int(np.count_nonzero(valid)) if constrained else len(rows)


def _domain(cfg):
    g = cfg.geometry
    return (g.L_dom_m, g.H_dom_m) + ((g.Lz_m,) if cfg.is_3d else ())


def _first_design(cfg, spec, count):
    if cfg.flags.desktop_hx_v1 and cfg.zones.enabled:
        template = cfg.to_dict()['zones']['config']
        first = template.pop('x_decision')
        _require(cfg.zones.axis == 'continuous' and template == spec,
                 'Use the original control layout and bounds for the template.')
        return np.asarray(first, dtype=float)
    return np.r_[np.full(count, cfg.geometry.L_cell_mm), np.full(count, cfg.geometry.t_wall_mm)]


def _sobol_designs(first, lower, upper, budget, seed, bound):
    sobol = qmc.Sobol(d=len(lower), scramble=True, seed=seed).random_base2((max(budget - 1, 1) - 1).bit_length())
    fixed = [first]
    if bound is not None and budget > 1 and bound['x_decision'] != first.tolist():
        fixed.append(bound['x_decision'])
    return np.vstack((*fixed, lower + sobol[:budget - len(fixed)] * (upper - lower)))


def _gradient_designs(frozen, cfg, lower, upper):
    spec, limits, domain = frozen['field_spec'], frozen['smoothness'], _domain(cfg)
    n = frozen['n_init']
    if frozen['method'] == 'sobol':
        n += frozen['n_iter'] * frozen['q_batch']
    first = _first_design(cfg, spec, len(lower) // 2)
    fixed = [first]
    if frozen.get('initial_design_policy') == 'mass_bound_v1':
        bound = mass_lower_bound(cfg, spec, frozen['mass_requirements']['solid_density_kg_m3'], len(lower) // 2)
        _require(bound == frozen['mass_lower_bound'], 'saved mass bound differs')
        if n > 1 and not np.allclose(first, bound['x_decision'], atol=1e-12, rtol=0):
            fixed.append(bound['x_decision'])
    checks = [gradients.validate_decision(x, spec, domain, limits) for x in fixed]
    consumed = 0
    if n > len(fixed):
        engine = qmc.Sobol(d=len(lower), scramble=True, seed=frozen['seed'])
        def blocks():
            nonlocal consumed
            size = (max(1, n - 1) - 1).bit_length()
            for i in range(8):
                rows = engine.random_base2(size + max(i - 1, 0))
                def candidates(rows):
                    nonlocal consumed
                    for row in rows:
                        consumed += 1
                        yield lower + row * (upper - lower)
                yield candidates(rows)
        pairs = gradients.feasible_batch(blocks(), n - len(fixed), spec, domain, limits, fixed)
        fixed.extend(x for x, _ in pairs)
        checks.extend(c for _, c in pairs)
    return np.asarray(fixed), dict(sobol_consumed=consumed, duplicate_atol=1e-12, seeded_checks=checks)


def _validate_resources(frozen, record=None):
    desktop = any(row['config'].get('flags', {}).get('desktop_hx_v1') for row in frozen['conditions'])
    if desktop or 'resources_sha256' in frozen or record is not None and 'resources_sha256' in record:
        from tm1.preprocess.desktop_hx import accepted_resources_sha256
        stamp = frozen.get('resources_sha256')
        _require(desktop and stamp in accepted_resources_sha256()
                 and (record is None or record.get('resources_sha256') == stamp),
                 'missing or different desktop HX resources')


def validate_continuous_search(frozen, record, original=None):
    """Check the frozen search and return the front derived from its observations."""
    _validate_resources(frozen, record)
    original = frozen if original is None else original
    cfg = _saved_conditions(frozen)[0][1]
    spec = frozen['field_spec']
    lo, hi = gradients.bounds(spec)
    bound = frozen.get('mass_lower_bound')
    if 'mass_requirements' in frozen:
        validate_mass_requirements(frozen['mass_requirements'], [c['condition_id'] for c in frozen['conditions']])
    if 'initial_design_policy' in frozen or 'mass_lower_bound' in frozen:
        _require(frozen.get('initial_design_policy') == 'mass_bound_v1' and 'mass_requirements' in frozen
                 and bound == mass_lower_bound(cfg, spec, frozen['mass_requirements']['solid_density_kg_m3'], len(lo) // 2),
                 'saved mass bound differs')
    if not any('smoothness' in doc or 'proposal_policy' in doc for doc in (original, frozen, record)):
        first = _first_design(cfg, spec, len(lo) // 2)
        budget = frozen['n_init'] + frozen['n_iter'] * frozen['q_batch']
        seeded = _sobol_designs(first, lo, hi, budget, frozen['seed'], bound)
        return _check_saved_search(record, frozen, seeded, lo, hi)
    domain = _domain(cfg)
    gradients.validate_saved_search(original, frozen, record, domain)
    _require('smoothness' in frozen, 'saved smoothness setting differs')
    seeded, metadata = _gradient_designs(frozen, cfg, lo, hi)
    _require(record.get('gradient_sampling') == metadata, 'saved sampling evidence differs')
    gradients.validate_saved_search(original, frozen, record, domain, seeded=seeded)
    front = _check_saved_search(record, frozen, seeded, lo, hi)
    seen = list(record['initial_designs'])
    for batch in record['proposals']:
        if frozen['method'] != 'sobol':
            _require(type(batch.get('restart_block')) is int and batch['restart_block'] in range(1, 9),
                     'saved restart block differs')
            _require(batch.get('sobol_consumed') == batch['restart_block'] * 5 * frozen['q_batch'],
                     'saved restart count differs')
            checks = batch.get('smoothness_checks')
            _require(isinstance(checks, list) and len(checks) == frozen['q_batch'], 'saved gradient checks differ')
            for v, saved in zip(batch['x_decisions'], checks, strict=True):
                actual = gradients.validate_decision(v, frozen['field_spec'], domain, frozen['smoothness'])
                _require(isinstance(saved, dict) and actual.keys() == saved.keys(), 'saved gradient fields differ')
                for f, row in actual.items():
                    factor = saved[f].get('reduction_factor') if isinstance(saved[f], dict) else None
                    _require(type(factor) in (int, float) and 0 < factor <= 1
                             and saved[f] == dict(row, reduction_factor=factor), 'saved gradient certificate differs')
        for v in batch['x_decisions']:
            _require(not any(np.allclose(v, old, atol=1e-12, rtol=0) for old in seen), 'duplicate saved proposal')
            seen.append(v)
    for key, check in record.get('continuous_checks', {}).items():
        _require(check['x_decision'] == record['history'][int(key)]['x_decision'], 'saved fine design differs')
    return front


def check_gradient_budget(spec, q):
    lo, hi = gradients.bounds(spec)
    variables = int(np.count_nonzero(hi > lo)) * q
    # SLSQP stores dense constraints and a dense workspace for each restart.
    _require(5 * 8 * 32 * variables ** 2 <= 512 * 1024**2,
             '梯度约束工作区超限，请减小 q 或控制点数。')


def _propose_bo(X, Y, lower, upper, ref_point, *, method, q_batch, seed, on_stage=None, gradient=None):
    from .bo_failure_model import _torch_seed
    import torch
    from botorch.acquisition.multi_objective.logei import qLogNoisyExpectedHypervolumeImprovement
    from botorch.acquisition.multi_objective.parego import qLogNParEGO
    from botorch.fit import fit_gpytorch_mll
    from botorch.models import SingleTaskGP
    from botorch.models.transforms import Standardize
    from botorch.optim import optimize_acqf
    from botorch.sampling.normal import SobolQMCNormalSampler
    from gpytorch.mlls import ExactMarginalLogLikelihood

    active = upper > lower
    train_X = torch.as_tensor((X[:, active] - lower[active]) / (upper[active] - lower[active]), dtype=torch.float64, device='cpu')
    train_Y = torch.as_tensor(Y, dtype=torch.float64, device='cpu')
    bounds = torch.stack((torch.zeros(int(active.sum()), dtype=torch.float64), torch.ones(int(active.sum()), dtype=torch.float64)))
    with _torch_seed(seed):
        if on_stage is not None: on_stage('model_fit')
        model = SingleTaskGP(train_X, train_Y, outcome_transform=Standardize(m=Y.shape[1]))
        fit_gpytorch_mll(ExactMarginalLogLikelihood(model.likelihood, model))
        if on_stage is not None: on_stage('proposal')
        sampler = SobolQMCNormalSampler(sample_shape=torch.Size([128]), seed=seed)
        if method == 'qlognei':
            from botorch.acquisition.logei import qLogNoisyExpectedImprovement
            from botorch.acquisition.objective import GenericMCObjective
            acq = qLogNoisyExpectedImprovement(model, X_baseline=train_X, sampler=sampler, prune_baseline=True, objective=GenericMCObjective(lambda s, X=None: s[..., 0]), constraints=[lambda s, i=i: s[..., i] for i in range(1, Y.shape[1])])
        elif method == 'qlognehvi': acq = qLogNoisyExpectedHypervolumeImprovement(model, ref_point=ref_point.tolist(), X_baseline=train_X, sampler=sampler, prune_baseline=True)
        else: acq = qLogNParEGO(model, X_baseline=train_X, sampler=sampler, prune_baseline=True)
        if gradient is not None:
            spec, domain, limits, history, diagnostics = gradient
            edges = gradients.control_edges(spec, domain, limits)
            rows = gradients.botorch_rows(edges, lower, upper)
            engine = qmc.Sobol(d=len(lower), scramble=True, seed=seed)
            block = 5 * q_batch
            raw = engine.random_base2((8 * block - 1).bit_length())
            def score(z):
                with torch.no_grad():
                    return acq(torch.as_tensor(z, dtype=torch.float64)).cpu().numpy()
            for i in range(8):
                start = raw[i * block:(i + 1) * block]
                repaired = np.array([gradients.make_feasible(lower + z * (upper - lower), spec, domain, limits)[0] for z in start])
                normalized = (repaired[:, active] - lower[active]) / (upper - lower)[active]
                initial = torch.as_tensor(normalized.reshape(5, q_batch, -1), dtype=torch.float64)
                cands, _ = optimize_acqf(
                    acq, bounds=bounds, q=q_batch, num_restarts=5, raw_samples=None,
                    batch_initial_conditions=initial, inequality_constraints=rows or None,
                    return_best_only=False, options={'batch_limit': 5, 'maxiter': 100})
                _require(cands.shape == initial.shape, 'invalid BO restart shape')
                try:
                    winners, checks = gradients.select_restart(cands.detach().cpu().numpy(), spec, domain, limits, score, history=history)
                except ValueError as exc:
                    if str(exc) != 'proposal_exhausted':
                        raise
                    continue
                diagnostics.update(restart_block=i + 1, sobol_consumed=(i + 1) * block, smoothness_checks=checks)
                return winners
            raise ValueError('proposal_exhausted')
        cands, _ = optimize_acqf(acq, bounds=bounds, q=q_batch, num_restarts=5, raw_samples=128, options={'batch_limit': 5, 'maxiter': 100})
    full = np.tile(lower, (q_batch, 1))
    full[:, active] += cands.detach().cpu().numpy() * (upper[active] - lower[active])
    return full

def _check_saved_input(record, frozen):
    for key in ('allow_low_re_corners', 'max_low_re_heat_share', 'allow_df_speed_admission', 'allow_calibration_transfer',
                'mass_requirements', 'initial_design_policy', 'mass_lower_bound'):
        _require((key in record) == (key in frozen), f'saved search {key} differs from the fixed input')
    for key, value in frozen.items():
        if key == 'conditions':
            curr, saved = deepcopy(record[key]), deepcopy(value)
            for rows in (curr, saved):
                for row in rows:
                    for side in 'AB': row['config']['fluid_' + side].update(u_mps=None, mass_flow_kg_s=None)
            _require(curr == saved, 'saved search conditions differ from the fixed input')
        elif key == 'mass_requirements':
            _require(record.get(key) == value, 'saved mass requirements differ from the fixed input (mass_requirements)')
        else: _require(record.get(key) == value, f'saved search {key} differs from the fixed input')


def _saved_observation(row, keys):
    objectives, values = row.get('objectives'), row.get('model_y')
    names = ('core_mass_kg', *keys) if keys else ('heat_gain_percent', 'pressure_ratio')
    _require(isinstance(objectives, dict) and isinstance(values, list)
             and all(type(objectives.get(k)) in (int, float) for k in names)
             and all(type(v) in (int, float) for v in values), 'invalid saved observation')
    expected = model_observation(objectives, constrained=bool(keys), constraint_names=keys)
    _require(values == expected and bool(np.isfinite(expected).all()), 'saved objectives differ from the model observations')
    if keys:
        _require(objectives['core_mass_kg'] > 0 and row.get('feasible') is all(v <= 0 for v in expected[1:]),
                 'saved feasibility must agree with every constraint')
    else:
        _require(row.get('feasible', True) is True, 'invalid unconstrained feasibility')
    return expected


def _check_mass_limits(row, requirements):
    checks = row.get('constraint_checks')
    _require(isinstance(checks, dict) and checks.keys() == requirements['conditions'].keys(),
             'saved constraint checks differ from the fixed conditions')
    worst = {}
    for cid, limits in requirements['conditions'].items():
        check = checks[cid]
        _require(isinstance(check, dict), 'invalid saved constraint check')
        residuals = []
        for key, (metric, unit, name, minimum) in _LIMIT_METRICS.items():
            if key not in limits:
                continue
            value = check.get('Q_W' if metric == 'Q_B' else f'{metric}_{unit}')
            _require(type(value) in (int, float) and np.isfinite(value), 'invalid saved constraint observation')
            ratio = value / limits[key]
            residual = 1. - ratio if minimum else ratio - 1.
            residuals.append(residual)
            worst[name] = max(worst.get(name, residual), residual)
        _require(check.get('residuals') == residuals and check.get('feasible') is all(v <= 0 for v in residuals),
                 'saved constraint checks differ from the frozen limits')
    _require(all(row['objectives'][k] == v for k, v in worst.items()), 'saved constraint objectives differ from the checks')


def _at_mass_bound(row, bound):
    return (bound is not None and row['status'] == 'completed' and row['feasible']
            and np.isclose(row['objectives']['core_mass_kg'], bound['mass_kg'], rtol=1e-12, atol=0.))


def _checked_front(record, mass):
    """Check the observations before deriving the feasible set and front."""
    keys = constraint_keys(mass) if mass else ()
    rows, observations = [], []
    for i, row in enumerate(record['history']):
        _require(isinstance(row, dict) and type(row.get('index')) is int and row['index'] == i
                 and row.get('directory') == f'design_{i:04d}', 'saved design index or directory differs')
        if row.get('status') != 'completed':
            _require(row.get('objectives') is None and row.get('model_y') is None, 'unfinished design has observations')
            continue
        if 'model_y' in row or record.get('format') == 'optimization_v1':
            observations.append(_saved_observation(row, keys))
        else:
            observations.append(model_observation(row['objectives'], constrained=bool(mass), constraint_names=keys))
        if mass:
            _check_mass_limits(row, mass)
            if bound := record.get('mass_lower_bound'):
                _require(row['objectives']['core_mass_kg'] >= bound['mass_kg'] * (1. - 1e-12),
                         'saved core mass is below the mass lower bound')
        rows.append(row)
    values = np.asarray(observations).reshape(-1, 1 + len(keys) if mass else 2)
    expected, feasible = _continuous_front(rows, values, constrained=bool(mass))
    if record.get('format') == 'optimization_v1':
        counts = dict(n_evaluated=len(rows) + sum(r['status'] == 'failed' for r in record['history']), n_usable=len(rows))
        if mass:
            counts['n_feasible'] = feasible
        for name, count in counts.items():
            _require(type(record.get(name)) is int and record[name] == count, f'saved {name} differs from history')
    return expected


def _check_saved_search(record, frozen, designs, lower, upper):
    _check_saved_input(record, frozen)
    n_init, q_batch = frozen['n_init'], frozen['q_batch']
    budget = n_init + frozen['n_iter'] * q_batch
    _require(type(record.get('design_budget')) is int and record['design_budget'] == budget and record['baseline']['directory'] == 'baseline'
             and record['initial_designs'] == designs[:n_init].tolist(), 'saved search budget, baseline or initial designs differ')
    decisions = [(0, x) for x in designs[:n_init].tolist()]
    _require(len(record['proposals']) <= frozen['n_iter'], 'saved search has too many proposals')
    for it, prop in enumerate(record['proposals'], 1):
        vals = np.asarray(prop['x_decisions'], dtype=float)
        _require(prop['iteration'] == it and _valid_proposals(vals, q_batch, lower, upper), 'saved proposal identity or bounds differ')
        if frozen['method'] == 'sobol':
            _require(bool(np.array_equal(vals, designs[n_init + (it - 1) * q_batch:n_init + it * q_batch])), 'saved Sobol proposals differ from the seeded sequence')
        decisions.extend((it, x) for x in vals.tolist())
    history = record['history']
    _require(len(history) <= len(decisions) and (not record['proposals'] or len(history) >= len(decisions) - q_batch),
             'saved history differs from the proposed design budget')
    _require(not history or record['baseline']['status'] == 'completed', 'saved history lacks a completed baseline')
    front = _checked_front(record, frozen.get('mass_requirements'))
    states = {'not_run', 'running', 'completed', 'failed', 'paused', 'cancelled'}
    for idx, (row, (it, dec)) in enumerate(zip(history, decisions)):
        _require(row['iteration'] == it and row['phase'] == ('initial' if it == 0 else 'iteration')
                 and row['x_decision'] == dec and row['status'] in states, 'saved history differs from the proposed design sequence')
        _require(row['status'] in ('completed', 'failed') or idx == len(history) - 1, 'unfinished design inside saved history')
    _require(record['status'] in states, 'unknown saved search status')
    if record['status'] == 'completed':
        _require(record.get('stage') == 'finished' and record['n_usable'] and record['n_evaluated'] == len(history),
                 'completed search has incomplete history')
        _require(record['iteration'] == history[-1]['iteration'], 'completed search iteration differs from history')
        attained = [i for i, row in enumerate(history) if _at_mass_bound(row, frozen.get('mass_lower_bound'))]
        if attained or record.get('stop_reason') is not None:
            _require(record.get('stop_reason') == 'mass_lower_bound' and attained == [len(history) - 1]
                     and history[-1]['iteration'] == len(record['proposals']), 'saved mass lower bound stop differs from history')
        else:
            _require(len(history) == budget, 'completed search did not evaluate its design budget')
    if record['ref_point'] is not None:
        vals = np.asarray([r['model_y'] for r in record['history'][:n_init] if r['status'] == 'completed'])
        _require(len(record['history']) >= n_init and bool(len(vals)) and record['ref_point'] == _compute_ref_point(vals).tolist(), 'saved reference point differs from the initial observations')
    return front


def _read_saved_batch(folder, batch, inputs, frozen, reference):
    from tm1.file_io.case_io import load_case
    from tm1.file_io.metrics_io import load_metrics
    from tm1.file_io.result_io import load_result
    from tm1.postprocess.api import evaluate

    mass = frozen.get('mass_requirements', {})
    allow_nu = mass.get('allow_nu_re_extrapolation', False)
    check_saved_batch_inputs(folder, batch, inputs, frozen, allow_nu)
    if batch['status'] == 'failed':
        _require(isinstance(batch['reason'], str) and batch['reason'].strip() and batch['objectives'] is None,
                 'failed condition batch must have a reason and no objectives')
    terminal = batch['status'] in ('completed', 'failed')
    policy = dict(allow_nu_re_extrapolation=allow_nu,
                  corner_limit=frozen.get('max_low_re_heat_share') if frozen.get('allow_low_re_corners') else None,
                  allow_df_speed_admission=frozen.get('allow_df_speed_admission', False),
                  allow_calibration_transfer=frozen.get('allow_calibration_transfer', False))
    summaries = {}
    for j, (item, (cid, config, fa, fb)) in enumerate(zip(batch['conditions'], inputs, strict=True), 1):
        sub = item['directory']
        _require(item['condition_id'] == cid and item['mass_flow_A_kg_s'] == fa and item['mass_flow_B_kg_s'] == fb
                 and re.fullmatch(rf'condition_{j:03d}(?:_resume_[0-9]{{3,}})*', sub),
                 'saved batch condition differs from the frozen study')
        if item['status'] == 'failed':
            _require(isinstance(item.get('reason'), str) and item['reason'].strip() and item.get('failure_kind')
                     and not (item.get('acceptance') or {}).get('passed') and (folder / sub / 'input.json').is_file(),
                     'failed condition batch lacks a failed condition')
            run = folder / sub / 'run'
            if (run / 'results.h5').is_file():
                # A qualification failure can leave both outputs. A usable native result cannot be hidden.
                field = load_result(run / 'results.h5')
                actual = evaluate(field)
                try:
                    _condition_metrics([(cid, field, actual)], (cid,), 'saved', **policy)
                except ValueError:
                    del field
                    continue
                raise ValueError('failed condition batch contains a usable native result')
            continue
        if item['status'] != 'completed':
            _require(not terminal and item['status'] in ('not_run', 'running', 'paused', 'cancelled'),
                     'terminal condition batch contains unfinished conditions')
            continue
        _require(item['acceptance']['passed'] is True and item['reason'] is None
                 and item['case_file'] == f'{sub}/case.yaml' and item['result_file'] == f'{sub}/run/results.h5'
                 and item['metrics_file'] == f'{sub}/run/metrics.json', 'saved condition paths or acceptance differ')
        case = load_case(folder / item['case_file'])
        _check_saved_condition(case, config, fa, fb, item['case_id'])
        result = folder / item['result_file']
        field = load_result(result)
        _validate_condition_field(field, case, config)
        limits = mass.get('conditions', {}).get(cid, {})
        perf = checked_performance(field, load_metrics(folder / item['metrics_file']), limits)
        _condition_metrics([(cid, field, perf)], (cid,), 'saved', **policy)
        summaries[cid] = dict(performance=perf, acceptance=item['acceptance'], result_file=result,
                              config_snapshot=case.config_snapshot)
        del field
    if not terminal:
        _require(batch['objectives'] is None, 'unfinished condition batch has objectives')
        return None, summaries
    base = {cid: summary['performance'] for cid, summary in (reference or {}).items()}
    performance = {cid: summary['performance'] for cid, summary in summaries.items()}
    expected = _batch_outcome(batch['conditions'], base, performance)
    _require(batch['status'] == expected['status'] and batch['reason'] == expected['reason'],
             'saved condition batch status or reason differs from its results')
    _require(batch['objectives'] == expected['objectives'], 'condition batch objectives differ from saved metrics')
    return expected['objectives'], summaries


def _check_saved_batches(root, frozen, record, *, recover=False):
    """Verify every retained observation before copying or publishing the study."""
    inputs = _saved_conditions(frozen)
    mass = frozen.get('mass_requirements')
    directories = {r['directory'] for r in record['history']}
    for path in root.glob('design_*/batch.json'):
        _require(not re.fullmatch(r'design_\d{4,}', path.parent.name) or path.parent.name in directories,
                 'saved history omits a condition batch')
    reference = None
    for row in (record['baseline'], *record['history']):
        folder = root / row['directory']
        pending = row['status'] not in ('completed', 'failed')
        if pending and not (folder / 'batch.json').exists():
            _require(not folder.exists() or not any(folder.iterdir()), 'unfinished design lacks its condition batch')
            continue
        try:
            batch = read_json(folder / 'batch.json')
            _require(batch['format'] == 'condition_batch_v1' and (pending or batch['status'] == row['status']),
                     'saved design status differs from its condition batch')
            settled = batch['status'] in ('completed', 'failed')
            _require(settled or batch['status'] in ('running', 'paused', 'cancelled'), 'invalid condition batch status')
            _require(not pending or not settled or recover, 'unsettled condition batch requires recovery before selection')
            zones = ZoneInputConfig() if reference is None else ZoneInputConfig(
                enabled=True, axis='continuous', config=dict(frozen['field_spec'], x_decision=row['x_decision']))
            conditions = [(n, replace(cfg, zones=zones), a, b) for n, cfg, a, b in inputs]
            objectives, summaries = _read_saved_batch(folder, batch, conditions, frozen, reference)
            if not settled:
                continue
            if pending:
                row.update(status=batch['status'], reason=batch['reason'])
                if batch['status'] == 'failed':
                    row['failure_kind'] = _batch_failure_kind(batch)
            if batch['status'] == 'failed':
                _require(row['reason'] == batch['reason'] and row['failure_kind'] == _batch_failure_kind(batch),
                         'saved failure differs from its condition batch')
                continue
            if reference is None:
                reference = summaries
                continue
            if mass:
                objectives, checks = mass_observation(summaries, mass)
                if pending:
                    row['constraint_checks'] = checks
                _require(row['constraint_checks'] == checks, 'retained constraint checks differ from the saved metrics')
            if pending:
                values = model_observation(objectives, constrained=bool(mass), constraint_names=constraint_keys(mass) if mass else ())
                row.update(objectives=objectives, model_y=values)
                if mass:
                    row['feasible'] = all(v <= 0 for v in values[1:])
            _require(row['objectives'] == objectives, 'retained design objectives differ from the saved batch')
        except (OSError, KeyError, TypeError) as exc:
            raise ValueError(f'Invalid saved batch evidence in {folder.name}: {exc}') from exc


def _outside_saved_search(search_directory, output_dir, message):
    dest = Path(output_dir).resolve()
    _require(not any(p.exists() and p.samefile(search_directory) for p in (dest, *dest.parents)), message)
    return dest
def _fixed_input(path):
    frozen = json.loads(path.read_text(encoding='utf-8'))
    _require(frozen.get('format') == 'optimization_v1', 'saved search does not have a supported fixed input')
    _validate_resources(frozen)
    return frozen
def _saved_conditions(frozen): return [(r['condition_id'], saved_condition_config(r), r['mass_flow_A_kg_s'], r['mass_flow_B_kg_s']) for r in frozen['conditions']]
def _frozen_run_kwargs(frozen):
    _require(('smoothness' in frozen) == ('proposal_policy' in frozen)
             and frozen.get('proposal_policy', gradients.POLICY) == gradients.POLICY, 'saved smoothness setting differs')
    return dict(**({'smoothness': gradients.normalize_smoothness(frozen['smoothness'])} if 'smoothness' in frozen else {}),
                mass_requirements=frozen.get('mass_requirements'), allow_low_re_corners=frozen.get('allow_low_re_corners', False),
                max_low_re_heat_share=frozen.get('max_low_re_heat_share', DEFAULT_MAX_LOW_RE_HEAT_SHARE),
                allow_df_speed_admission=frozen.get('allow_df_speed_admission', False),
                allow_calibration_transfer=frozen.get('allow_calibration_transfer', False), **{k: frozen[k] for k in _FIXED_SETTINGS})

def run_multi_condition_optimization(
    conditions, *, output_dir, method='qlognehvi', n_init=16, n_iter=8, q_batch=1, seed=0, field_spec=None, smoothness=None,
    control=RunControl(), workers=None, on_update=None, pause_check=None, mass_requirements=None, on_output_created=None,
    allow_low_re_corners=False, max_low_re_heat_share=DEFAULT_MAX_LOW_RE_HEAT_SHARE, allow_df_speed_admission=False, allow_calibration_transfer=False,
) -> dict:
    return _run_multi_condition_optimization(conditions, output_dir=output_dir, method=method, n_init=n_init, n_iter=n_iter, q_batch=q_batch, seed=seed,
        field_spec=field_spec, smoothness=smoothness, control=control, workers=workers, on_update=on_update, pause_check=pause_check, mass_requirements=mass_requirements,
        on_output_created=on_output_created, allow_low_re_corners=allow_low_re_corners, max_low_re_heat_share=max_low_re_heat_share,
        allow_df_speed_admission=allow_df_speed_admission, allow_calibration_transfer=allow_calibration_transfer)

def resume_multi_condition_optimization(checkpoint_file, *, output_dir, control=RunControl(), workers=None, on_update=None, pause_check=None, on_output_created=None):
    source = Path(checkpoint_file).resolve(strict=True)
    _require(source.name == 'optimization.json', 'select optimization.json to continue a search')
    dest = _outside_saved_search(source.parent, output_dir, 'the recovery directory must be outside the saved search')
    manifest = snapshot_manifest(source.parent)
    record, frozen = read_json(source), _fixed_input(source.with_name('optimization-input.json'))
    return _run_multi_condition_optimization(_saved_conditions(frozen), output_dir=dest, control=control, workers=workers, on_update=on_update,
        pause_check=pause_check, on_output_created=on_output_created, resume_from=(source.parent, record, frozen, manifest), **_frozen_run_kwargs(frozen))

def repeat_multi_condition_optimization(input_file, *, output_dir, on_output_created, control=RunControl(), workers=None, on_update=None, pause_check=None):
    given = Path(input_file).absolute(); source = given.resolve(strict=True)
    _require(source.name == 'optimization-input.json', 'select optimization-input.json to repeat a search')
    dest = Path(output_dir).resolve()
    for d in (given.parent, source.parent):
        if (d / 'optimization.json').exists(): dest = _outside_saved_search(d, output_dir, 'the new search directory must be outside the saved search')
    frozen = _fixed_input(source)
    report_path = source.with_name('optimization.json')
    if report_path.is_file():
        validate_continuous_search(frozen, json.loads(report_path.read_text(encoding='utf-8')))
    return _run_multi_condition_optimization(_saved_conditions(frozen), output_dir=dest, control=control, workers=workers, on_update=on_update,
        pause_check=pause_check, on_output_created=on_output_created, **_frozen_run_kwargs(frozen))

def _run_multi_condition_optimization(
    conditions, *, output_dir, on_output_created, method='qlognehvi', n_init=16, n_iter=8, q_batch=1, seed=0,
    field_spec=None, smoothness=None, control=RunControl(), workers=None, on_update=None, pause_check=None, resume_from=None,
    mass_requirements=None, allow_low_re_corners=False, max_low_re_heat_share=DEFAULT_MAX_LOW_RE_HEAT_SHARE,
    allow_df_speed_admission=False, allow_calibration_transfer=False,
) -> dict:
    _require(method in ('qlognehvi', 'qlognparego', 'qlognei', 'sobol'), 'method must be qlognehvi, qlognparego, qlognei or sobol')
    corner_policy = research_admission_settings(allow_low_re_corners, max_low_re_heat_share, allow_df_speed_admission=allow_df_speed_admission, allow_calibration_transfer=allow_calibration_transfer)
    constrained = mass_requirements is not None
    _require(not (method == 'qlognei' and not constrained) and not (constrained and method not in ('qlognei', 'sobol')), 'Core-mass requirements need qlognei or sobol; qlognei needs requirements')
    for name, val, lo in (('n_init', n_init, 1), ('n_iter', n_iter, 0), ('q_batch', q_batch, 1), ('seed', seed, 0)):
        _require(type(val) is int and val >= lo, f'{name} must be an integer >= {lo}')
    inputs = deepcopy(tuple(conditions))
    _require(bool(inputs), 'conditions must not be empty')
    workers, ids = condition_worker_count(workers, len(inputs), control), [r[0] for r in inputs]
    _require(all(isinstance(x, str) and x for x in ids) and len(set(ids)) == len(ids), 'conditions require unique nonempty IDs')
    if constrained: mass_requirements = validate_mass_requirements(mass_requirements, ids)
    keys = constraint_keys(mass_requirements) if constrained else ()
    for name, cfg, fa, fb in inputs:
        _require(isinstance(cfg, ComputeConfig), 'condition config must be ComputeConfig', TypeError)
        _require(not (cfg.flags.per_cell_hx_transfer or cfg.flags.graded_t_study or cfg.flags.graded_l_study or cfg.flags.graded_lt_sensitivity_study),
                 'multi_condition_optimizer does not permit per_cell_hx_transfer or graded_t_study, graded_l_study, or graded_lt_sensitivity_study')
        validate_inlet_temperatures(name, cfg.fluid_A.T_in_K, cfg.fluid_B.T_in_K)
        _require(bool(np.all(np.isfinite([fa, fb]))) and min(fa, fb) > 0, 'total mass flows must be finite and positive')
    inputs = tuple((n, replace(c, zones=c.zones if c.flags.desktop_hx_v1 else ZoneInputConfig(), fluid_A=replace(c.fluid_A, mass_flow_kg_s=a), fluid_B=replace(c.fluid_B, mass_flow_kg_s=b)), a, b) for n, c, a, b in inputs)
    config, fkeys = inputs[0][1], ('geometry', 'zones', 'solver', 'bc_A', 'bc_B', 'flags', 'df_mode', 'sco2_nu', 'extrap', 'envelope_mode')
    dimension, first = (3 if config.is_3d else 2), asdict(config)
    for _, curr, _, _ in inputs[1:]:
        cd = asdict(curr)
        _require(not any(cd[k] != first[k] for k in fkeys) and not any(cd['fluid_' + s]['type'] != first['fluid_' + s]['type'] for s in 'AB'), 'all conditions must use the same geometry and evaluation settings')

    spec = dict(n_ctrl_x=3, n_ctrl_y=3, symmetric_y=False, spline_order=2, L_bounds=[4., 8.], t_bounds=[.3, .6], **({'n_ctrl_z': 3} if dimension == 3 else {}))
    if config.flags.desktop_hx_v1:
        if config.zones.enabled and field_spec is None:
            field_spec = {k: v for k, v in config.to_dict()['zones']['config'].items() if k != 'x_decision'}
        if field_spec is not None and 'n_ctrl_z' not in field_spec:
            spec.pop('n_ctrl_z', None)
    if field_spec is not None:
        _require('x_decision' not in field_spec, 'field_spec describes the search space; omit x_decision')
        spec.update(deepcopy(field_spec))
    dim_cnt = decision_dim(spec['n_ctrl_x'], spec['n_ctrl_y'], spec['symmetric_y'], n_ctrl_z=spec.get('n_ctrl_z'))
    _require(dim_cnt <= qmc.Sobol.MAXDIM, f'{method} initialization supports at most {qmc.Sobol.MAXDIM} variables; this control layout has {dim_cnt}')
    lower, upper = decision_bounds(spec['n_ctrl_x'], spec['n_ctrl_y'], spec['symmetric_y'], spec['L_bounds'], spec['t_bounds'], n_ctrl_z=spec.get('n_ctrl_z'))
    _require(bool(np.any(upper > lower)), 'A search needs at least one variable field; use a single calculation for fixed L/t')
    count = len(lower) // 2
    uniform_x = _first_design(config, spec, count)
    if smoothness is not None:
        smoothness = gradients.normalize_smoothness(smoothness)
        if method != 'sobol':
            check_gradient_budget(spec, q_batch)
    seed_zones = ZoneInputConfig(enabled=True, axis='continuous', config={**spec, 'x_decision': uniform_x.tolist()})
    for _, curr, _, _ in inputs: replace(curr, zones=seed_zones).validate_static_inputs()
    versions = {'scipy': scipy_version, **(_bo_versions() if method != 'sobol' else {})}

    budget = n_init + n_iter * q_batch
    bound = None
    policy = resume_from[2].get('initial_design_policy') if resume_from is not None else ('mass_bound_v1' if constrained else None)
    if policy is not None:
        _require(policy == 'mass_bound_v1' and constrained, 'Unknown initialization policy for this search')
        bound = mass_lower_bound(config, spec, mass_requirements['solid_density_kg_m3'], count)

    root = Path(output_dir).resolve()
    frozen = dict(
        format='optimization_v1', method=method, backend=control.backend, seed=seed, dimension=dimension, field_spec=spec,
        software_versions=versions, n_init=n_init, n_iter=n_iter, q_batch=q_batch,
        conditions=[dict(condition_id=n, config=c.to_dict(), mass_flow_A_kg_s=a, mass_flow_B_kg_s=b) for n, c, a, b in inputs],
        **corner_policy, **({'mass_requirements': mass_requirements} if constrained else {}),
        **({'initial_design_policy': policy, 'mass_lower_bound': bound} if bound is not None else {}),
    )
    if config.flags.desktop_hx_v1:
        from tm1.preprocess.desktop_hx import resources_sha256
        frozen.update(resources_sha256=resources_sha256(), reference_design='uniform',
                      initial_design='template' if config.zones.enabled else 'uniform')
    sampling = {}
    if smoothness is not None:
        frozen.update(smoothness=smoothness, proposal_policy=gradients.POLICY)
        designs, sampling['gradient_sampling'] = _gradient_designs(frozen, config, lower, upper)
    else:
        designs = _sobol_designs(uniform_x, lower, upper, budget, seed, bound)
    if resume_from is not None:
        source_root, saved, saved_input, manifest = resume_from
        if config.flags.desktop_hx_v1:
            # Preserve the original input and report together after verification.
            _validate_resources(saved_input, saved)
            frozen['resources_sha256'] = saved_input['resources_sha256']
        _require(saved_input == frozen, 'saved search input or software versions differ from this execution')
        validate_continuous_search(frozen, saved)
        _check_saved_batches(source_root, frozen, deepcopy(saved), recover=True)
        copy_verified_tree(source_root, root, manifest, exclude='optimization.json', on_output_created=on_output_created)
        copied_input = _fixed_input(root / 'optimization-input.json')
        _require(copied_input == frozen, 'copied snapshot input differs from the fixed input')
        validate_continuous_search(copied_input, saved)
        record = saved
        _check_saved_batches(root, copied_input, record, recover=True)
        record.update(status='running', stage='baseline', iteration=0, reason=None, workers=workers, resumed_from=str(source_root))
        record.pop('stop_reason', None)
        history = record['history']
    else:
        root.mkdir(parents=True, exist_ok=False)
        if on_output_created is not None: on_output_created(root)
        _write_json(root / 'optimization-input.json', frozen)
        history = []
        record = dict(
            **deepcopy(frozen), **sampling, workers=workers, design_budget=budget, baseline_batches=1, status='running', stage='baseline', reason=None, iteration=0,
            objective_directions={'core_mass_kg': 'minimize'} if constrained else {'heat_gain_percent': 'maximize', 'pressure_ratio': 'minimize'},
            model_objectives=['-core_mass_kg', *keys] if constrained else ['heat_gain_percent', '-pressure_ratio'],
            ref_point=None, baseline=dict(directory='baseline', status='not_run', reason=None), initial_designs=designs[:n_init].tolist(),
            proposals=[], history=history, pareto_indices=[], n_evaluated=0, n_usable=0, **({'n_feasible': 0} if constrained else {}),
        )

    cursor, started, prior_elapsed, batch_started, proposal_started, condition_states = 0, perf_counter(), record.get('elapsed_s', 0.), None, None, []

    def observations():
        rows = [r for r in history if r['status'] == 'completed']
        return np.asarray([r['x_decision'] for r in rows]).reshape(-1, len(lower)), np.asarray([r['model_y'] for r in rows]).reshape(-1, 1 + len(keys) if constrained else 2), rows

    def notify():
        if on_update is None: return
        now, proposals = perf_counter(), record['proposals']
        finished = [r for r in (record['baseline'], *history) if r['status'] in ('completed', 'failed') and 'elapsed_s' in r]
        pending_props, eta = (n_iter - len(proposals) if method != 'sobol' else 0), None
        if finished and (not pending_props or proposals):
            mean_b = float(np.mean([r['elapsed_s'] for r in finished]))
            eta = (budget + 1 - len(finished)) * mean_b - (min(now - batch_started, mean_b) if batch_started is not None else 0.)
            if pending_props:
                mean_p = float(np.mean([r['elapsed_s'] for r in proposals]))
                eta += pending_props * mean_p - (min(now - proposal_started, mean_p) if proposal_started is not None else 0.)
        if record['status'] != 'running': eta = 0. if record['status'] == 'completed' else None
        on_update(dict(report=deepcopy(record), conditions=deepcopy(condition_states), elapsed_s=prior_elapsed + now - started, eta_s=eta))

    def batch_update(states):
        nonlocal condition_states
        condition_states = states; notify()

    notifications = {**({'on_update': batch_update} if on_update is not None else {}), **({'pause_check': pause_check} if pause_check is not None else {})}

    def publish(primary_error=None, *, verify_prefix=False):
        try:
            _, values, rows = observations()
            record['pareto_indices'], n_feasible = _continuous_front(rows, values, constrained=constrained)
            if constrained: record['n_feasible'] = n_feasible
            record.update(n_evaluated=sum(r['status'] in ('completed', 'failed') for r in history), n_usable=len(rows), elapsed_s=prior_elapsed + perf_counter() - started)
            if verify_prefix:
                check_front_indices(record, _checked_front(record, mass_requirements))
            _write_json(root / 'optimization.json', record)
        except Exception as err:
            if primary_error is None: raise
            primary_error.add_note(f'Could not save {root / "optimization.json"}: {err!r}'); _log.exception('Could not save optimization checkpoint'); raise primary_error
        try: notify()
        except Exception as err:
            if primary_error is None: raise
            primary_error.add_note(f'Search update failed: {err}'); raise primary_error

    def check_stop():
        control.check_cancelled()
        if pause_check is not None and pause_check(): raise PausedRun(root / 'optimization.json')
    def set_stage(stage): record['stage'] = stage; publish(); check_stop()
    def bound_attained():
        if bound is None or cursor != len(history): return False
        for r in history:
            if _at_mass_bound(r, bound):
                record.update(status='completed', stage='finished', reason=None, stop_reason='mass_lower_bound'); control.report_progress(100); return True
        return False
    highest_progress = int(100 * sum(r['status'] in ('completed', 'failed') for r in (record['baseline'], *history)) / (budget + 1))
    def batch_control(unit):
        highest = 0
        def progress(pct):
            nonlocal highest, highest_progress
            highest = max(highest, pct); highest_progress = max(highest_progress, int(100 * (unit + highest / 100) / (budget + 1))); control.report_progress(highest_progress)
        return replace(control, progress=progress if control.progress is not None else None)
    def evaluate_batch(conds, directory, unit, base=None):
        return evaluate_compact_condition_batch(conds, output_dir=root / directory, baseline=base, control=batch_control(unit), workers=workers, **notifications,
                                                resume_saved=resume_from is not None, **corner_policy, allow_nu_re_extrapolation=bool(constrained and mass_requirements.get('allow_nu_re_extrapolation', False)))

    def evaluate_design(x, iteration):
        nonlocal batch_started, condition_states, cursor
        if smoothness is not None:
            gradients.validate_decision(x, spec, _domain(config), smoothness)
        previous = deepcopy(history[cursor]) if cursor < len(history) else None
        if previous is None:
            row = dict(index=cursor, iteration=iteration, phase='initial' if iteration == 0 else 'iteration', x_decision=np.asarray(x).tolist(),
                       directory=f'design_{cursor:04d}', status='running', reason=None, objectives=None, model_y=None)
            history.append(row)
        else: row = history[cursor]
        cursor += 1; check_stop()
        if row['status'] == 'failed': batch_control(row['index'] + 1).report_progress(100); return
        if row['status'] != 'completed': row.update(status='running', reason=None)
        condition_states, batch_started, primary_error = [], perf_counter(), None
        publish()
        try:
            check_stop()
            zones = ZoneInputConfig(enabled=True, axis='continuous', config={**spec, 'x_decision': row['x_decision']})
            result = evaluate_batch([(n, replace(c, zones=zones), a, b) for n, c, a, b in inputs], row['directory'], row['index'] + 1, baseline['summaries'])
            if result['status'] != 'completed':
                _require(not (previous is not None and previous['status'] == 'completed'), 'retained design no longer has a completed batch')
                row.update(status='failed', reason=result.get('reason') or 'condition batch failed', failure_kind=_batch_failure_kind(result)); return
            objectives = result['objectives']
            if constrained:
                objectives, checks = mass_observation(result['summaries'], mass_requirements)
                _require(not (previous is not None and previous['status'] == 'completed' and checks != previous['constraint_checks']), 'retained constraint checks differ from the saved observation')
                row['constraint_checks'] = checks
            _require(not (previous is not None and previous['status'] == 'completed' and objectives != previous['objectives']), 'retained design objectives differ from its saved observation')
            y = model_observation(objectives, constrained=constrained, constraint_names=keys)
            _require(bool(np.all(np.isfinite(y))), 'completed condition batch returned nonfinite objectives')
            row.update(status='completed', objectives=objectives, model_y=y, **({'feasible': all(v <= 0 for v in y[1:])} if constrained else {}))
        except (CancelledError, PausedRun) as exc:
            primary_error = exc
            if previous is None or previous['status'] != 'completed': row.update(status='paused' if isinstance(exc, PausedRun) else 'cancelled', reason=str(exc))
            raise
        except Exception as exc:
            primary_error = exc; row.update(status='failed', failure_kind='other', reason=f'{type(exc).__name__}: {exc}', objectives=None, model_y=None); raise
        finally:
            if previous is None or previous['status'] != 'completed' or 'elapsed_s' not in previous:
                row['elapsed_s'] = (previous or {}).get('elapsed_s', 0.) + perf_counter() - batch_started
            batch_started = None
            try: publish(primary_error)
            finally: primary_error = None

    publish(verify_prefix=resume_from is not None)
    primary_error = None
    try:
        check_stop()
        if record['baseline']['status'] == 'failed': record.update(status='failed', reason='Uniform baseline batch failed'); return record
        if record['baseline']['status'] != 'completed': record['baseline']['status'] = 'running'
        publish(); batch_started = perf_counter()
        reference_inputs = [(n, replace(c, zones=ZoneInputConfig()), a, b) for n, c, a, b in inputs]
        try: baseline = evaluate_batch(reference_inputs, 'baseline', 0)
        finally: record['baseline']['elapsed_s'] = record['baseline'].get('elapsed_s', 0.) + perf_counter() - batch_started; batch_started = None
        record['baseline'].update(status=baseline['status'], reason=baseline.get('reason'))
        if baseline['status'] != 'completed':
            record['baseline']['failure_kind'] = _batch_failure_kind(baseline)
            record.update(status='failed', reason='Uniform baseline batch failed'); return record
        inputs = tuple((n, replace(ComputeConfig.from_dict(mutable_data(baseline['summaries'][n]['config_snapshot'])), zones=config.zones), a, b) for n, _, a, b in inputs)
        for archived, (_, cfg, _, _) in zip(record['conditions'], inputs): archived['config'] = cfg.to_dict()
        record['stage'] = 'initial'
        for x in designs[:n_init]:
            evaluate_design(x, 0)
            if bound_attained(): return record
        initial = [r for r in history[:n_init] if r['status'] == 'completed']
        X, Y, reference = np.asarray([r['x_decision'] for r in initial]), np.asarray([r['model_y'] for r in initial]), None
        if len(Y) and not constrained: reference = _compute_ref_point(Y); record['ref_point'] = reference.tolist()
        if n_iter > 0 and method != 'sobol' and (len(X) < 2 or len(np.unique(X, axis=0)) < 2):
            record.update(status='failed', reason='BO requires at least two distinct usable initial designs'); return record
        publish()
        for it in range(1, n_iter + 1):
            check_stop(); record.update(stage='evaluation' if it <= len(record['proposals']) else 'proposal', iteration=it)
            condition_states, proposal_started = [], perf_counter(); publish()
            diagnostics = {}
            if it <= len(record['proposals']): proposed = record['proposals'][it - 1]['x_decisions']
            elif method == 'sobol': proposed = designs[n_init + (it - 1) * q_batch:n_init + it * q_batch]
            else:
                X, Y, _ = observations()
                options = {}
                if smoothness is not None:
                    options['gradient'] = (spec, _domain(config), smoothness, [r['x_decision'] for r in history], diagnostics)
                proposed = _propose_bo(X, Y, lower, upper, reference, method=method, q_batch=q_batch,
                                       seed=seed + it, on_stage=set_stage, **options)
            proposed = np.asarray(proposed, dtype=float)
            _require(_valid_proposals(proposed, q_batch, lower, upper), 'proposed decisions must be finite and inside the complete field bounds')
            if smoothness is not None:
                for x in proposed:
                    gradients.validate_decision(x, spec, _domain(config), smoothness)
            if it > len(record['proposals']): record['proposals'].append(dict(**diagnostics, iteration=it, x_decisions=proposed.tolist(), elapsed_s=perf_counter() - proposal_started))
            proposal_started, record['stage'] = None, 'evaluation'; publish()
            for x in proposed:
                evaluate_design(x, it)
                if bound_attained(): return record
        check_stop()
        has_usable = bool(observations()[2])
        record.update(status='completed' if has_usable else 'failed', stage='finished', reason=None if has_usable else 'No usable design observations')
    except (CancelledError, PausedRun) as exc:
        primary_error, status = exc, ('paused' if isinstance(exc, PausedRun) else 'cancelled')
        if record['baseline']['status'] == 'running': record['baseline'].update(status=status, reason=str(exc))
        record.update(status=status, reason=str(exc)); raise
    except Exception as exc:
        primary_error, msg = exc, f'{type(exc).__name__}: {exc}'
        if record['baseline']['status'] == 'running': record['baseline'].update(status='failed', failure_kind='other', reason=msg)
        record.update(status='failed', reason=msg)
        for row in history:
            if row['status'] == 'running': row.update(status='failed', failure_kind='other', reason=msg)
        raise
    finally:
        try: publish(primary_error)
        finally: primary_error = None
    return record
