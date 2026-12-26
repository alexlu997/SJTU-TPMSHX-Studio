"""Normalize port templates for design verification and parametric search."""

from collections.abc import Mapping
from typing import Any

_SHANGHAI_PORT_RATIOS = {'in_ctr_frac': 154.0 / 182.0, 'in_w_frac': 42.0 / 182.0, 'out_ctr_frac': 28.0 / 182.0, 'out_w_frac': 42.0 / 182.0}

def normalize_template(port_template, fraction, *, require_pairs: bool) -> dict[str, Any]:
    if isinstance(port_template, str):
        kind = port_template.strip().lower()
        if kind not in ('full_open', 'shanghai_staggered'):
            raise ValueError(f'unsupported port_template: {port_template!r}')
        return {'kind': kind}
    if not isinstance(port_template, Mapping):
        raise ValueError('port_template must be a template name or mapping')
    kind = str(port_template.get('kind', 'partial_template')).strip().lower()
    if kind in ('full_open', 'shanghai_staggered'):
        if extra := set(port_template) - {'kind'}:
            raise ValueError(f'{kind} port_template does not accept extra keys: {sorted(extra)}')
        return {'kind': kind}
    if kind != 'partial_template':
        raise ValueError(f'unsupported port_template kind: {kind!r}')
    normalized: dict[str, Any] = {'kind': 'partial_template'}
    for side in ('side_A', 'side_B'):
        if (raw := port_template.get(side)) is None:
            continue
        if not isinstance(raw, Mapping):
            raise ValueError(f'port_template.{side} must be a mapping')
        spec: dict[str, Any] = {}
        if raw.get('dir') is not None:
            if type(raw['dir']) is not int or not 0 <= raw['dir'] <= 5:
                raise ValueError(f'port_template.{side}.dir must be an integer in 0..5')
            spec['dir'] = raw['dir']
        for end in ('in', 'out'):
            for mid, label in (('', 'window'), ('_z', 'z-window')):
                ck, wk = f'{end}{mid}_ctr_frac', f'{end}{mid}_w_frac'
                if (require_pairs or mid) and ((ck in raw) != (wk in raw)):
                    raise ValueError(f'port_template.{side} must provide {ck} and {wk} together')
                if ck in raw:
                    spec[ck] = fraction(raw[ck], f'port_template.{side}.{ck}', allow_zero=True)
                if wk in raw:
                    spec[wk] = fraction(raw[wk], f'port_template.{side}.{wk}')
                if ck in spec and wk in spec:
                    lo, hi = spec[ck] - 0.5 * spec[wk], spec[ck] + 0.5 * spec[wk]
                    if lo < -1e-12 or hi > 1.0 + 1e-12:
                        detail = f' [{lo}, {hi}]' if not mid else ''
                        raise ValueError(f'port_template.{side} {end} {label}{detail} exceeds [0, 1]')
        normalized[side] = spec
    return normalized

def _cross_axis_indices(direction: int) -> tuple[int, int]:
    axis = direction // 2
    return (1, 2) if axis == 0 else (0, 2) if axis == 1 else (0, 1)

def _cross_spans(direction: int, L_dom: float, H_dom: float, Lz: float) -> tuple[float, float]:
    c1, c2 = _cross_axis_indices(direction)
    lengths = (L_dom, H_dom, Lz)
    return lengths[c1], lengths[c2]
