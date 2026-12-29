"""Compare notebook probes with the original PhasePlan samples."""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any

import numpy as np

MAX_XYZ = 1e-4
MAX_PHASE = 0.01
MAX_GRAD = 0.01
MAX_SURFACE = 0.02
_MANDATORY_PROBE_COLS = (
    'x_mm', 'y_mm', 'z_mm',
    'Px', 'Py', 'Pz',
    'Jxx', 'Jxy', 'Jxz',
    'Jyx', 'Jyy', 'Jyz',
    'Jzx', 'Jzy', 'Jzz',
    'Fsolid',
)
_OPTIONAL_DIAG_COLS = ('residual', 'tangent', 'regular')
_OPTIONAL_FOOT_COLS = ('d_mm', 'T_foot_mm')
_ALLOWED_PROBE_COLS = frozenset((*_MANDATORY_PROBE_COLS, *_OPTIONAL_DIAG_COLS, *_OPTIONAL_FOOT_COLS))


def _finite_float(val: Any, label: str) -> float:
    if isinstance(val, bool):
        raise ValueError(f'{label}: boolean is not a valid float')
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f'{label}: non-finite value {val!r}')
    return out


def verify_probe_csv(
    expected_probes: list[dict[str, Any]],
    actual_csv_path: Path,
    *,
    L_ref_mm: float,
    t_min_mm: float,
    max_phase_rad: float = MAX_PHASE,
    max_grad_rel: float = MAX_GRAD,
    max_surface_frac: float = MAX_SURFACE,
    cancel=None,
) -> dict[str, Any]:
    """Compare workstation nTop probe_values.csv against C++ PhasePlan truth probes."""
    L_ref = _finite_float(L_ref_mm, 'L_ref_mm')
    t_min = _finite_float(t_min_mm, 't_min_mm')
    lim_p = _finite_float(max_phase_rad, 'max_phase_rad')
    lim_j = _finite_float(max_grad_rel, 'max_grad_rel')
    lim_f = _finite_float(max_surface_frac, 'max_surface_frac')
    if L_ref <= 0.0 or t_min <= 0.0 or lim_p <= 0.0 or lim_j <= 0.0 or lim_f <= 0.0:
        raise ValueError('Probe tolerance and scale parameters must be strictly positive finite numbers')
    if not expected_probes:
        raise ValueError('expected_probes must be non-empty')

    with actual_csv_path.open('r', encoding='utf-8', newline='') as stream:
        reader = csv.reader(stream, strict=True)
        clean_header = next(reader, [])
        if not clean_header:
            raise ValueError(f'{actual_csv_path}: missing CSV header')
        if len(set(clean_header)) != len(clean_header):
            raise ValueError(f'{actual_csv_path}: duplicate column names in header {clean_header!r}')
        missing_cols = [col for col in _MANDATORY_PROBE_COLS if col not in clean_header]
        if missing_cols:
            raise ValueError(f'{actual_csv_path}: missing mandatory probe columns {missing_cols!r}')
        unknown_cols = [col for col in clean_header if col not in _ALLOWED_PROBE_COLS]
        if unknown_cols:
            raise ValueError(f'{actual_csv_path}: unknown probe columns {unknown_cols!r}')
        diag_present = [col for col in _OPTIONAL_DIAG_COLS if col in clean_header]
        if diag_present and len(diag_present) != len(_OPTIONAL_DIAG_COLS):
            raise ValueError(
                f'{actual_csv_path}: partial projection diagnostics {diag_present!r}; '
                f'must supply all of {list(_OPTIONAL_DIAG_COLS)} or none'
            )
        foot_present = [col for col in _OPTIONAL_FOOT_COLS if col in clean_header]
        if foot_present and len(foot_present) != len(_OPTIONAL_FOOT_COLS):
            raise ValueError(
                f'{actual_csv_path}: partial foot-point columns {foot_present!r}; '
                f'must supply both {list(_OPTIONAL_FOOT_COLS)} or neither'
            )
        rows: list[dict[str, float]] = []
        for idx, raw_row in enumerate(reader):
            if cancel is not None and cancel():
                raise InterruptedError('cancelled')
            if len(raw_row) != len(clean_header):
                raise ValueError(f'{actual_csv_path}: row {idx} has missing or extra columns')
            if idx >= len(expected_probes):
                raise ValueError('Probe row count mismatch: extra rows')
            rows.append({k: float(v) for k, v in zip(clean_header, raw_row, strict=True)})

    if len(rows) != len(expected_probes):
        raise ValueError(f'Probe row count mismatch: actual {len(rows)} vs expected {len(expected_probes)}')

    diag_checked = len(diag_present) == len(_OPTIONAL_DIAG_COLS)
    foot_checked = len(foot_present) == len(_OPTIONAL_FOOT_COLS)

    peaks = {name: 0 for name in ('xyz', 'phase', 'gradient', 'surface')}
    max_xyz = 0.0
    max_dp = 0.0
    max_dj_spec = 0.0
    max_dj_fro = 0.0
    max_df_frac = 0.0
    scale_j = L_ref / (2.0 * math.pi)
    violations: list[str] = []

    for i, (exp, act) in enumerate(zip(expected_probes, rows, strict=True)):
        if cancel is not None and cancel():
            raise InterruptedError('cancelled')
        # Validate reference probe shapes and finiteness so corrupt references cannot silently pass.
        for key in ('xyz_mm', 'P', 'J'):
            if any(isinstance(v, (bool, np.bool_)) for v in np.asarray(exp.get(key), dtype=object).flat):
                raise ValueError('Boolean probe reference')
        exp_xyz = np.asarray(exp.get('xyz_mm'), dtype=np.float64)
        exp_p = np.asarray(exp.get('P'), dtype=np.float64)
        exp_j = np.asarray(exp.get('J'), dtype=np.float64)
        exp_f = _finite_float(exp.get('F'), f'expected_probes[{i}].F')
        t_loc = _finite_float(exp['T'] if 'T' in exp else t_min, f'expected_probes[{i}].T')
        if exp_xyz.shape != (3,) or exp_p.shape != (3,) or exp_j.shape != (3, 3):
            raise ValueError(f'expected_probes[{i}] has invalid xyz/P/J shape')
        if not (np.isfinite(exp_xyz).all() and np.isfinite(exp_p).all() and np.isfinite(exp_j).all() and t_loc > 0.0):
            raise ValueError(f'expected_probes[{i}] contains non-finite or non-positive reference values')

        act_xyz = np.array([act['x_mm'], act['y_mm'], act['z_mm']], dtype=np.float64)
        act_p = np.array([act['Px'], act['Py'], act['Pz']], dtype=np.float64)
        act_j = np.array(
            [
                [act['Jxx'], act['Jxy'], act['Jxz']],
                [act['Jyx'], act['Jyy'], act['Jyz']],
                [act['Jzx'], act['Jzy'], act['Jzz']],
            ],
            dtype=np.float64,
        )
        f_act = float(act['Fsolid'])
        if not (np.isfinite(act_xyz).all() and np.isfinite(act_p).all() and np.isfinite(act_j).all() and math.isfinite(f_act)):
            violations.append(f'row {i}: non-finite probe output')
            continue

        dxyz = float(np.max(np.abs(act_xyz - exp_xyz)))
        if dxyz > max_xyz:
            peaks['xyz'] = i
            max_xyz = dxyz
        if dxyz > MAX_XYZ:
            violations.append(f'row {i}: probe xyz mismatch {act_xyz.tolist()} vs {exp_xyz.tolist()}')

        dp = float(np.max(np.abs(act_p - exp_p)))
        if dp > max_dp:
            peaks['phase'] = i
            max_dp = dp

        diff_j = act_j - exp_j
        dj_spec = float(np.linalg.norm(diff_j, ord=2) * scale_j)
        dj_fro = float(np.linalg.norm(diff_j, ord='fro') * scale_j)
        if dj_spec > max_dj_spec:
            peaks['gradient'] = i
            max_dj_spec = dj_spec
        max_dj_fro = max(max_dj_fro, dj_fro)

        df_frac = abs(f_act - exp_f) / t_loc
        if df_frac > max_df_frac:
            peaks['surface'] = i
            max_df_frac = df_frac

        # Strict < max_phase_rad per Section 5.4 gate; <= for J and F ratios.
        if dp >= lim_p:
            violations.append(f'row {i}: |dP|={dp:.6g} rad >= {lim_p}')
        if dj_spec > lim_j:
            violations.append(f'row {i}: spectral |dJ|={dj_spec:.6g} > {lim_j}')
        if df_frac > lim_f:
            violations.append(f'row {i}: |dF|/T={df_frac:.6g} > {lim_f}')

        foot_near = False
        if foot_checked:
            d_val = act['d_mm']
            tf_val = act['T_foot_mm']
            if not (math.isfinite(d_val) and math.isfinite(tf_val) and tf_val > 0.0):
                violations.append(f'row {i}: invalid d_mm={d_val!r} or T_foot_mm={tf_val!r}')
                continue
            expected_f_from_foot = abs(d_val) - 0.5 * tf_val
            if abs(f_act - expected_f_from_foot) > 1e-5 * max(1.0, tf_val):
                violations.append(
                    f'row {i}: Fsolid={f_act:.6g} disagrees with |d_mm|-T_foot_mm/2={expected_f_from_foot:.6g}'
                )
            foot_near = abs(d_val) <= 0.55 * tf_val + 1e-9

        if diag_checked:
            res_val = act['residual']
            tan_val = act['tangent']
            reg_val = act['regular']
            # Native wall_at() enforces near-wall bounds iff |d| <= 0.55*T (F <= 0.05*T); optional foot columns cannot cancel it.
            near_wall = (exp_f <= 0.05 * t_loc + 1e-9) or (f_act <= 0.05 * t_loc + 1e-9) or foot_near
            if not math.isfinite(res_val) or res_val < 0.0:
                violations.append(f'row {i}: invalid residual={res_val!r} (must be finite >= 0)')
            elif near_wall and res_val > 1e-4 * t_min:
                violations.append(f'row {i}: near-wall residual={res_val:.6g} > {1e-4 * t_min:.6g}')
            if not math.isfinite(tan_val) or tan_val < 0.0:
                violations.append(f'row {i}: invalid tangent={tan_val!r} (must be finite >= 0)')
            elif near_wall and tan_val > 1e-3 * t_min:
                violations.append(f'row {i}: near-wall tangent={tan_val:.6g} > {1e-3 * t_min:.6g}')
            if not math.isfinite(reg_val) or reg_val not in (0.0, 1.0) or reg_val != 1.0:
                violations.append(f'row {i}: invalid regular={reg_val!r} (must be 1)')

    return {
        'passed': len(violations) == 0,
        'count': len(rows),
        'max_xyz_err_mm': max_xyz,
        'max_error_rows': peaks,
        'foot_points_checked': foot_checked,
        'projection_diagnostics_checked': diag_checked,
        'max_phase_err_rad': max_dp,
        'max_grad_spectral_err_rel': max_dj_spec,
        'max_grad_fro_err_rel': max_dj_fro,
        'max_surface_err_frac': max_df_frac,
        'violations': violations[:20],
    }
