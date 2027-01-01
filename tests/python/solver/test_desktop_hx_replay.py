"""Replay desktop HX cases, checkpoints and physical permutations."""

from dataclasses import replace
from hashlib import sha256
import json

import numpy as np
import pytest

from tests.python.worker.test_desktop_hx_matrix import cfg, control
from tm1.compute import compute
from tm1.cpp_interface import _native_df
from tm1.data_types.portable_data import mutable_data
from tm1.data_types.persistence_validation import validate_result, validate_case
from tm1.preprocess.api import prepare_case
from tm1.preprocess import desktop_hx
from tm1.data_types.compute_config import ZoneInputConfig, PartialBCConfig
from tm1.applications.recovery import compute_run, resume_run, PausedRun
from tm1.file_io.case_io import load_case, save_case
from tm1.file_io.result_io import load_result, load_result_header, save_result
from tm1.solvers.api import run_case


def resource_copy(tmp_path, monkeypatch, newline):
    """Build an independent checkout and return its old raw-byte digest."""
    folder = tmp_path / ('crlf' if newline == b'\r\n' else 'lf')
    folder.mkdir(exist_ok=True)
    hashes = {}
    for name in ('desktop_hx_v1', 'preparation_df_v1', 'model_parameters_v1', 'co2_segment2_v1', 'sco2_effective_nu'):
        data = (desktop_hx._RESOURCES / (name + '.json')).read_bytes().replace(b'\r\n', b'\n')
        raw = data.replace(b'\n', newline)
        (folder / (name + '.json')).write_bytes(raw)
        hashes[name] = sha256(raw).hexdigest()
    monkeypatch.setattr(desktop_hx, '_RESOURCES', folder)
    return sha256(json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@pytest.mark.parametrize('newline', [b'\n', b'\r\n'])
def test_archive_and_checkpoint_across_line_endings(tmp_path, monkeypatch, newline):
    conf = cfg(layout='XY')
    first = resource_copy(tmp_path, monkeypatch, newline)
    canonical = desktop_hx.resources_sha256()
    folder = tmp_path / 'paused'
    with monkeypatch.context() as old:
        old.setattr(desktop_hx, 'resources_sha256', lambda: first)
        with pytest.raises(PausedRun):
            compute_run(conf, folder, case_id='hx', checkpoint_interval_s=1., control=control(), pause_check=lambda: True)
        compute_run(conf, tmp_path / 'done', case_id='hx', checkpoint_interval_s=1., control=control())
    other = resource_copy(tmp_path, monkeypatch, b'\r\n' if newline == b'\n' else b'\n')
    assert first != other
    assert desktop_hx.resources_sha256() == canonical == (first if newline == b'\n' else other)
    assert set(desktop_hx.accepted_resources_sha256()) == {first, other}
    case = load_case(folder / 'case.yaml')
    assert case.parameters['calibration_evidence']['resources_sha256'] == first
    _, result, _ = resume_run(folder / 'checkpoint.h5', tmp_path / 'resumed', control=control())
    path = tmp_path / 'done/results.h5'
    for archived in (load_result_header(path), load_result(path)):
        assert archived.metadata['calibration_evidence'] == result.metadata['calibration_evidence']
        assert archived.metadata['calibration_evidence']['resources_sha256'] == first
    for name, coefficient in (
        ('desktop_hx_v1', b'0.028'), ('preparation_df_v1', b'3.2788759419747464'),
        ('model_parameters_v1', b'8.314'), ('co2_segment2_v1', b'10000.0'), ('sco2_effective_nu', b'4.1064'),
    ):
        model = desktop_hx._RESOURCES / (name + '.json')
        original = model.read_bytes()
        changed = original.replace(coefficient, str(float(coefficient) + .01).encode(), 1)
        assert json.loads(changed) != json.loads(original)
        model.write_bytes(changed)
        assert not {first, other}.intersection(desktop_hx.accepted_resources_sha256())
        for load, saved in ((load_case, folder / 'case.yaml'), (load_result_header, path), (load_result, path)):
            with pytest.raises(ValueError, match='calibration evidence'):
                load(saved)
        model.write_bytes(original)


@pytest.mark.parametrize('dim', [2, 3])
@pytest.mark.parametrize('a,f', [('co2', 'sco2'), ('air', 'water')])
def test_constant_field_and_signed_limit(dim, a, f):
    c = cfg(dim, a, f)
    constant = replace(
        c, zones=replace(c.zones, config={**c.zones.config, 'x_decision': [7.0] * 4 + [0.6] * 4})
    )
    uniform = replace(c, zones=ZoneInputConfig())
    _, r, _ = compute(constant, control=control())
    _, u, _ = compute(uniform, control=control())
    for field in ('Ta', 'Tb', 'Ts', 'P_thermal_A', 'P_thermal_B', 'h_vA', 'h_vB', 'K_ss'):
        np.testing.assert_array_equal(r.fields[field], u.fields[field])
    modes = []
    for d in (-1e-10, 0.0, 1e-10):
        _, v, _ = compute(replace(c, geometry=replace(c.geometry, delta_levelset=d)), control=control())
        modes.append(v.metadata['thermal_mode'])
    assert len(set(modes)) == 1


@pytest.mark.parametrize('dim', [2, 3])
def test_checkpoint_roundtrip(tmp_path, dim):
    cf = cfg(dim, 'co2', 'sco2')
    with pytest.raises(PausedRun):
        compute_run(
            cf, tmp_path / 'paused', checkpoint_interval_s=1.0, control=control(), pause_check=lambda: True
        )
    checkpoint = tmp_path / 'paused' / 'checkpoint.h5'
    from tm1.applications.recovery import read_run_checkpoint

    state, case, record = read_run_checkpoint(checkpoint)
    stamp = record['desktop_hx_v1']['prepared_sha256']
    assert state.native_state['desktop_hx_v1'] == stamp
    for invalid in (
        {k: v for k, v in state.native_state.items() if k != 'desktop_hx_v1'},
        dict(state.native_state, desktop_hx_v1='stale'),
    ):
        with pytest.raises(ValueError, match='checkpoint'):
            run_case(case, control(), resume_state=invalid)
    out = tmp_path / 'resumed'
    c, result, metrics = resume_run(checkpoint, out, control=control())
    _, direct, _ = compute(cf, control=control())
    assert metrics.qualification['exploratory_scorable']
    assert c.parameters['calibration_evidence']['overall']['evidence_sha256'] == stamp
    assert load_result_header(out / 'results.h5').case_id == c.case_id
    replay = run_case(load_case(out / 'case.yaml'), control())
    for other in (result, replay, load_result(out / 'results.h5')):
        for k in ('Ta', 'Tb', 'Ts', 'h_vA', 'h_vB', 'P_thermal_A', 'P_thermal_B'):
            np.testing.assert_array_equal(direct.fields[k], other.fields[k])
        assert other.metadata['calibration_evidence'] == direct.metadata['calibration_evidence']


@pytest.mark.parametrize('dim', [2, 3])
def test_missing_changed_and_reordered_fields_are_rejected(dim, tmp_path):
    c, r, _ = compute(cfg(dim), control=control())
    save_case(c, tmp_path / 'case.yaml')
    save_result(r, tmp_path / 'result.h5')
    r = load_result(tmp_path / 'result.h5')
    for key in ('forchheimer_scale_A', 'forchheimer_scale_B', 'eps_B', 'A_0_A', 'D_h_B', 'sampled_L_mm'):
        fields = dict(c.design_fields)
        fields[key] = fields[key].copy()
        fields[key].flat[0] += 1e-6
        with pytest.raises(ValueError):
            validate_case(replace(c, design_fields=fields))
        del fields[key]
        with pytest.raises((ValueError, KeyError)):
            run_case(replace(c, design_fields=fields), control())
    for key in ('desktop_hx_v1', 'sco2_nu', 'calibration_evidence'):
        params = dict(c.parameters)
        del params[key]
        with pytest.raises((ValueError, KeyError)):
            validate_case(replace(c, parameters=params))
    md = mutable_data(r.metadata)
    del md['df_metadata']['B']['drag_basis']
    with pytest.raises((ValueError, KeyError)):
        validate_result(replace(r, metadata=md))
    md = mutable_data(r.metadata)
    md['calibration_evidence']['sides']['A']['measured_match'] = True
    with pytest.raises(ValueError):
        validate_result(replace(r, metadata=md))


@pytest.mark.parametrize('axis', range(6))
def test_physical_to_flow_direction(axis):
    c = cfg(3, 'air', 'co2', layout='XYZ')
    w = (0.03, 0.06, 0.06)[axis // 2]
    bc = PartialBCConfig(dir=axis, in_ctr=w / 2, in_w=w, out_ctr=w / 2, out_w=w)
    other = replace(c.bc_A, dir=1) if axis // 2 else c.bc_B
    case, result, _ = compute(replace(c, bc_A=bc, bc_B=other), control=control())
    assert result.run_status['converged']
    design = case.design_fields
    for s, fl in [('A', 'air'), ('B', 'co2')]:
        sf = _native_df.resolve_hx_v1(c.geometry.tpms, fl, design['sampled_L_mm'], design['sampled_t_mm'])
        np.testing.assert_array_equal(sf, design['forchheimer_scale_' + s])
        entry = result.metadata['df_metadata'][s]
        assert entry['scale_F'] == 1.0 and entry['scale_K'] == 1.0
        for k, field in [('applied_cF', design['cF_per_m'] * sf), ('applied_K', design['K_m2'])]:
            np.testing.assert_allclose(
                [entry[k]['min'], entry[k]['max']], [field.min(), field.max()], rtol=1e-12
            )


@pytest.mark.parametrize('axis', range(4))
def test_local_inertial_drag_before_average(axis):
    c = cfg(2, 'air', 'air')
    w = 0.03 if axis < 2 else 0.06
    bc = PartialBCConfig(dir=axis, in_ctr=w / 2, in_w=w, out_ctr=w / 2, out_w=w)
    case = prepare_case(replace(c, bc_A=bc, bc_B=c.bc_B if axis < 2 else c.bc_A), case_id='mean')
    d = case.design_fields
    base = d['cF_per_m']
    sf = d['forchheimer_scale_A']
    stream = axis // 2
    expected = (base * sf).mean(axis=1 - stream)
    assert not np.allclose(expected, base.mean(axis=1 - stream) * sf.mean(axis=1 - stream))
    flow = case.parameters['flow_inputs']['A']
    np.testing.assert_allclose(flow['cF_per_m'], expected[::-1] if axis % 2 else expected, rtol=1e-12)


@pytest.mark.parametrize('shape', [(16, 12, 8), (17, 13, 9)])
def test_startup_resamples_the_control_field(shape, monkeypatch, tmp_path):
    monkeypatch.setenv('TPMSHX_PHASE_C', '1')
    c = cfg(layout='XYZ')
    cfg3 = replace(c, solver=replace(c.solver, Nx=shape[0], Ny=shape[1], Nz=shape[2]))
    case, result, metrics = compute(cfg3, control=control())
    assert metrics.qualification['physical']['passed']
    reference = prepare_case(c, case_id='independent-coarse').design_fields
    for s, packed in zip('AB', case.parameters['hx_bootstrap'], strict=True):
        trace = result.metadata['diagnostics']['coarse_bootstrap_trace'][s]
        assert trace['decision'] == 'applied' and trace['actual_levels'] == 1
        k, f, e = packed.reshape(3, 8, 6, 4)
        if shape == (16, 12, 8):
            np.testing.assert_array_equal(k, reference['K_m2'])
            np.testing.assert_array_equal(f, reference['cF_per_m'] * reference['forchheimer_scale_' + s])
            np.testing.assert_array_equal(e, 2 * reference['eps_' + s])
        else:
            assert not np.array_equal(k, reference['K_m2'])
    save_result(result, tmp_path / 'startup.h5')
    load_result_header(tmp_path / 'startup.h5')
    reloaded = load_result(tmp_path / 'startup.h5')
    np.testing.assert_array_equal(reloaded.fields['Ta'], result.fields['Ta'])
    corrupt = mutable_data(case.parameters)
    corrupt['hx_bootstrap'][0][0] *= 1.1
    with pytest.raises(ValueError):
        validate_case(replace(case, parameters=corrupt))


def test_admission_rejects_foreign_reasons():
    from tm1.postprocess.research_admission import evaluate_research_acceptance

    _, result, metrics = compute(cfg(), control=control())
    for key in ('optimization', 'design'):
        for attr in ('reasons', 'transfer_flags', 'speed_extrapolation_flags'):
            gate = mutable_data(metrics.qualification)
            gate[key][attr] = [*gate[key].get(attr, ()), 'unapproved']
            assert not evaluate_research_acceptance(result, gate)['passed']
    gate = mutable_data(metrics.qualification)
    gate['optimization']['requirements']['convergence'] = False
    assert not evaluate_research_acceptance(result, gate)['passed']


@pytest.mark.parametrize('dim', [2, 3])
def test_preflight_uses_only_open_cells(dim):
    from tm1.preprocess.preflight import preflight_config

    cf = cfg(dim, top='Diamond')
    cf = replace(
        cf, bc_A=replace(cf.bc_A, dir=1, in_ctr=0.0075, in_w=0.015), fluid_A=replace(cf.fluid_A, u_mps=0.0001)
    )
    report = preflight_config(cf)
    prepared = prepare_case(cf, case_id='open')
    evidence = report.calibration_evidence
    actual = mutable_data(prepared.parameters['calibration_evidence'])
    assert actual == evidence
    row = evidence['sides']['A']
    assert row['drag']['campaign'] == 'water-air-hx-7-6'
    event = next(r for r in row['reasons'] if r['code'] == 'nu_re')
    assert event['count'] == (3 if dim == 2 else 12)


def test_graded_3d_axis_swap_and_checkpoint_resume_consistency(tmp_path):
    """Graded 3D fields must match across mirrored axis swap and exact checkpoint resume."""
    c_base = cfg(3, 'air', 'water', layout='XYZ')
    c_base = replace(
        c_base,
        geometry=replace(c_base.geometry, L_dom_m=0.04, H_dom_m=0.04, Lz_m=0.04),
        solver=replace(c_base.solver, Nx=6, Ny=6, Nz=6),
        bc_A=PartialBCConfig(dir=0, in_ctr=0.02, in_w=0.04, out_ctr=0.02, out_w=0.04),
        bc_B=PartialBCConfig(dir=2, in_ctr=0.02, in_w=0.04, out_ctr=0.02, out_w=0.04),
    )
    # Flip along y for reverse-B mirror check on identical cube domain,
    # and transpose x <-> z with dir_A=4 (+z) for cross-axis swap symmetry.
    x_dec = list(c_base.zones.config['x_decision'])
    l_ctrl = np.asarray(x_dec[:8], dtype=float).reshape(2, 2, 2)
    t_ctrl = np.asarray(x_dec[8:], dtype=float).reshape(2, 2, 2)
    x_mir = np.concatenate([l_ctrl[:, ::-1, :].ravel(), t_ctrl[:, ::-1, :].ravel()]).tolist()
    c_mir = replace(
        c_base,
        bc_B=replace(c_base.bc_B, dir=3),
        zones=replace(c_base.zones, config={**c_base.zones.config, 'x_decision': x_mir}),
    )
    x_swap = np.concatenate([np.transpose(l_ctrl, (2, 1, 0)).ravel(), np.transpose(t_ctrl, (2, 1, 0)).ravel()]).tolist()
    c_swap = replace(
        c_base,
        bc_A=PartialBCConfig(dir=4, in_ctr=0.02, in_w=0.04, out_ctr=0.02, out_w=0.04),
        zones=replace(c_base.zones, config={**c_base.zones.config, 'x_decision': x_swap}),
    )

    _, res_a, met_a = compute(c_base, control=control())
    _, res_b, met_b = compute(c_mir, control=control())
    _, res_s, met_s = compute(c_swap, control=control())
    assert res_a.run_status['converged'] and res_b.run_status['converged'] and res_s.run_status['converged']
    dp_a1, dp_b1 = met_a.metrics['dP_A'].value, met_a.metrics['dP_B'].value
    dp_a2, dp_b2 = met_b.metrics['dP_A'].value, met_b.metrics['dP_B'].value
    dp_a3, dp_b3 = met_s.metrics['dP_A'].value, met_s.metrics['dP_B'].value
    assert abs(dp_a1 - dp_a2) / max(abs(dp_a1), 1.0) < 1e-4
    assert abs(dp_b1 - dp_b2) / max(abs(dp_b1), 1.0) < 1e-4
    assert abs(dp_a1 - dp_a3) / max(abs(dp_a1), 1.0) < 1e-4
    assert abs(dp_b1 - dp_b3) / max(abs(dp_b1), 1.0) < 1e-4

    # Verify save/checkpoint resume reproduces exact graded fields on the same build.
    with pytest.raises(PausedRun):
        compute_run(
            c_base, tmp_path / 'graded_paused', checkpoint_interval_s=1.0,
            control=control(), pause_check=lambda: True,
        )
    _, res_resumed, met_resumed = resume_run(
        tmp_path / 'graded_paused' / 'checkpoint.h5', tmp_path / 'graded_resumed', control=control()
    )
    for key in ('Ta', 'Tb', 'Ts', 'P_thermal_A', 'P_thermal_B'):
        np.testing.assert_array_equal(res_a.fields[key], res_resumed.fields[key])
    assert met_resumed.metrics['dP_A'].value == pytest.approx(dp_a1, rel=1e-12)
    assert met_resumed.metrics['dP_B'].value == pytest.approx(dp_b1, rel=1e-12)
