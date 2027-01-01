"""Read a sealed desktop result without granting field access."""
from contextlib import ExitStack
import json
import math
import re

from tm1.applications.protocol.framing import ProtocolError
from .history_store import (
    _digest, _pin_members, inlet_summary, _read_bounded_json, _require_pos_int, _require_uuid,
    open_verified_archive_outputs, solved_evidence,
)


def _require(ok):
    if not ok:
        raise ProtocolError(-32000, 'result.invalid', '报告数据与封存结果不一致。')


def _tri(value):
    _require(value is None or type(value) is bool)
    return value


def _facts(item, config, resolved, attempt, header, perf, metrics_sha):
    _require(header.result_id == perf.source_result_id == attempt['result_id']
             and header.case_id == attempt['case_id'])
    shape = [len(header.grid['d'+a]) for a in header.grid['axis_order']]
    dim = len(shape)
    _require(dim == item['dimension'] and dim in (2, 3))
    requested = [config['solver']['N'+a] for a in 'xyz'[:dim]]
    inlets = inlet_summary(config, resolved)
    for side, data in inlets.items():
        fluid = config['fluid_'+side]
        data.update({k: resolved['fluid_'+side][k] for k in ('type', 'P_in_Pa')})
        _require(all(data[k] == fluid[k] for k in ('type', 'T_in_K', 'P_in_Pa')))
        _require(all(type(data[k]) in (float, int) and math.isfinite(data[k])
                     for k in ('T_in_K', 'P_in_Pa', 'u_mps')))
        if data['control'] == 'velocity':
            _require(data['u_mps'] == fluid['u_mps'] and data['mass_flow_kg_s'] is None)
        else:
            mass = data['mass_flow_kg_s']
            _require(data['control'] == 'mass' and type(mass) in (float, int) and math.isfinite(mass) and mass > 0)
    build = json.loads(attempt['build_fingerprint_json'])['digest']
    _require(isinstance(build, str) and re.fullmatch('[a-f0-9]{64}', build))
    axes = [list(map(float, header.grid['d'+axis])) for axis in header.grid['axis_order']]
    metrics = {}
    core_specs = {
        'Q': 'W/m' if dim == 2 else 'W', 'dP_A': 'Pa', 'dP_B': 'Pa',
        'T_out_A': 'K', 'T_out_B': 'K', 'energy_imbalance_rel': '1',
    }
    h30_specs = {
        'LMTD': 'K', 'UA': 'W/(m K)' if dim == 2 else 'W/K', 'U': 'W/(m2 K)',
        'effectiveness': '1', 'NTU': '1',
        'h_v_A': 'W/(m3 K)', 'h_v_B': 'W/(m3 K)',
        'h_A_A': 'W/(m2 K)', 'h_A_B': 'W/(m2 K)',
        'Nu_A': '1', 'Nu_B': '1', 'Re_A': '1', 'Re_B': '1',
        'f_D_A': '1', 'f_D_B': '1', 'f_F_A': '1', 'f_F_B': '1',
    }
    def _record_metric(name, unit):
        metric = perf.metrics[name]
        _require(metric.spec.unit == unit and type(metric.value) is not bool)
        if metric.status == 'available':
            _require(type(metric.value) in (float, int) and math.isfinite(metric.value))
        else:
            _require(metric.status in ('unsupported', 'insufficient_data', 'invalid') and metric.value is None)
        metrics[name] = dict(value=metric.value, unit=unit, status=metric.status, reason=metric.reason)
    for name, unit in core_specs.items():
        _record_metric(name, unit)
    for name, unit in h30_specs.items():
        if name in perf.metrics:
            _record_metric(name, unit)
    design = perf.qualification['design']
    gates = design['requirements']
    physical, applicability = (_tri(gates[k]) for k in ('physical', 'applicability'))
    converged = _tri(header.run_status['converged'])
    status = design['status']
    _require(status in ('eligible', 'rejected', 'unverified'))
    _require(status != 'eligible' or (converged and physical and applicability))
    for key, flag in (('physical', physical), ('applicability', applicability)):
        if flag is not None:
            _require(item['eligibility'][key] == ('passed' if flag else 'failed'))
    _require(gates['convergence'] is converged)
    _require(all(type(reason) is str for reason in design['reasons']))
    _require(item['converged'] is converged and item['eligibility']['design'] == status
             and all(metrics['Q'][k] == v for k, v in item['Q'].items()))
    diagnostics = list(header.metadata['diagnostics']['warnings_list'])
    _require(all(type(s) is str for s in diagnostics))
    return dict(format='RunFacts/v1', job_id=attempt['job_id'], result_id=header.result_id, case_id=header.case_id,
                root_job_id=attempt['root_job_id'], attempt_no=attempt['attempt_no'], metrics_sha256=metrics_sha,
                build_sha256=build, config_sha256=_digest(config), axes_sha256=_digest(axes),
                geometry=config['geometry'], ports={side: config['bc_'+side] for side in 'AB'},
                settings_sha256=_digest({k: v for k, v in config.items()
                                         if k not in ('geometry', 'bc_A', 'bc_B', 'fluid_A', 'fluid_B')}),
                result_sha256=attempt['result_sha256'], number=item['number'], label=item['label'],
                row_version=item['row_version'], state='completed', topology=config['geometry']['tpms'],
                dimension=dim, actual_shape=shape, requested_shape=requested, cell_count=math.prod(shape),
                inlets=inlets, metrics=metrics, converged=converged, physics_ok=physical,
                applicability_ok=applicability, eligibility=status, diagnostics=diagnostics,
                nu_only_applicability=item['nu_only_applicability'],
                reasons=list(design['reasons']))


def report_facts(service, *, job_id, row_version, expected_result_id=None, expected_sha256=None):
    from tm1.file_io.metrics_io import load_metrics
    from tm1.file_io.result_io import load_result_header

    store = service.history
    jid = _require_uuid(job_id, 'params.job_id')
    version = _require_pos_int(row_version, 'params.row_version')
    store.retry_pending_seals(jid)
    db = store._db()
    attempt = db.execute('SELECT * FROM attempts WHERE job_id=?', (jid,)).fetchone()
    if not attempt:
        raise ProtocolError(-32000, 'history.not_found', '本机没有这条历史记录。')
    entry = db.execute('SELECT * FROM entries WHERE number=?', (attempt['number'],)).fetchone()
    if not entry or entry['row_version'] != version or entry['current_job_id'] != jid:
        raise ProtocolError(-32000, 'history.conflict', '历史记录已变更。')
    if entry['check_reason'] == 'seal_pending':
        raise ProtocolError(-32000, 'result.not_ready', '历史封存待核验，请稍后重试。')
    if attempt['state'] != 'completed' or entry['state'] != 'completed':
        raise ProtocolError(-32000, 'result.not_ready', '计算尚未完成。')
    if ((expected_result_id is not None and expected_result_id != attempt['result_id'])
            or (expected_sha256 is not None and expected_sha256 != attempt['result_sha256'])):
        raise ProtocolError(-32000, 'result.identity_mismatch', '报告引用与结果身份不符。')
    sid, rid = attempt['session_id'], attempt['request_id']
    folder = store.job_dir(sid, jid)
    try:
        with ExitStack() as pins:
            _pin_members(pins, store.root, store._root_final_path, folder, ('history.json',))
            rec = _read_bounded_json(store.root, folder/'history.json')
            config, resolved, _, _ = store._verify_record_binding(db, entry, attempt, rec, jid=jid)
            terminal = rec['terminal_summary']
            _require(config['geometry']['tpms'] == entry['topology'])
            _require(all(config['fluid_'+side]['type'] == entry['fluid_'+side.lower()] for side in 'AB'))
            _require(terminal['state'] == 'completed' and all(
                terminal[k] == attempt[k] for k in ('result_id', 'case_id', 'result_sha256')))
            arc = dict(root=store.root, root_final_path=store._root_final_path, session_id=sid, request_id=rid,
                       result_sha256=attempt['result_sha256'], metrics_sha256=terminal['metrics_sha256'],
                       revoke=lambda: store.revoke_authorization(jid))
            _require(all(re.fullmatch('[a-f0-9]{64}', arc[k]) for k in ('result_sha256', 'metrics_sha256')))
            with open_verified_archive_outputs(dict(job_id=jid, _archive=arc)) as (result, metrics):
                header = load_result_header(result, include_model_parameters=False)
                perf = load_metrics(metrics)
                item = store._entry_summary(entry, qualification=perf.qualification, inlets=inlet_summary(config, resolved))
                facts = _facts(item, config, resolved, attempt, header, perf, terminal['metrics_sha256'])
                if config['flags'].get('desktop_hx_v1'):
                    record = solved_evidence(header, resolved, rec['physics'], attempt['result_id'])
                    _require(record == terminal.get('calibration_evidence'))
                    facts.update(calibration_evidence=record, nu_only_applicability=False)
                else:
                    _require('calibration_evidence' not in header.metadata and header.metadata['df_metadata']['mode'] == 'cfd_smooth')
                return facts
    except ProtocolError:
        raise
    except (ValueError, KeyError, TypeError, OSError, AttributeError, OverflowError) as exc:
        raise ProtocolError(-32000, 'result.invalid', '封存结果或资格记录损坏。') from exc
