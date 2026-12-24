"""Derive a desktop display flag. Keep the recorded design decision intact."""

from collections.abc import Mapping


def is_nu_only_applicability(qualification, converged) -> bool:
    if converged is not True or not isinstance(qualification, Mapping):
        return False
    design = qualification.get('design')
    app = qualification.get('applicability')
    if not isinstance(design, Mapping) or not isinstance(app, Mapping):
        return False
    req = design.get('requirements')
    reasons = design.get('reasons')
    if (design.get('status') != 'rejected'
            or not isinstance(req, Mapping) or req.get('physical') is not True
            or req.get('applicability') is not False
            or any(v is not True for k, v in req.items() if k != 'applicability')
            or not isinstance(reasons, (list, tuple)) or not reasons
            or any(r != 'applicability' for r in reasons)):
        return False
    checks = app.get('checks')
    if (app.get('missing') not in ([], ()) or not isinstance(checks, (list, tuple))
            or app.get('status', 'failed') != 'failed' or app.get('passed', False) is not False):
        return False
    failed = False
    for row in checks:
        if not isinstance(row, Mapping):
            return False
        if any(type(v) is not int or v != 0 for k, v in row.items() if 'nonfinite' in k):
            return False
        source = row.get('source')
        if not isinstance(source, (list, tuple)) or not source or not isinstance(source[0], str):
            return False
        nu = source[0] in ('nu', 'nu_raw')
        if row.get('passed') is True:
            if row.get('status') != 'within_original' and not (nu and row.get('status') == 'within_margin'):
                return False
        # The native stage uses "invalid" for nonfinite samples.
        elif row.get('passed') is False and nu and row.get('status') == 'outside_limit':
            failed = True
        else:
            return False
    return failed
