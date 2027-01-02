"""Project local report events into a disposable, independent SQLite index."""
from contextlib import closing, ExitStack
import hashlib
import json
import os
import re
import sqlite3
from uuid import uuid4

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.history_store import (
    _ensure_local_subtree, _pin_members, _require_uuid, _UUID_RE,
)

_FIELDS = ('schema_version', 'thread_id', 'seq', 'utc_ms', 'kind', 'prev_hash')
_COLUMNS = ('id', 'title', 'utc_ms', 'status', 'hidden', 'seq', 'health', 'hash')
_SCHEMA = ('CREATE TABLE threads(id TEXT PRIMARY KEY,title TEXT,utc_ms INTEGER,status TEXT,'
           'hidden INTEGER,seq INTEGER,health TEXT,hash TEXT)')
_LIMIT = 16 * 1024 * 1024
_COMPACTION_KEYS = frozenset(('format', 'first_kept_seq', 'evidence_seqs', 'summary',
                              'tokens_before', 'trigger', 'mode'))
_SWEEP_PROPOSED_KEYS = frozenset(('format', 'phase', 'sweep_id', 'sweep_hash', 'base_kind',
                                  'base_label', 'base_preset', 'base_run', 'base_changes',
                                  'auto_grid', 'parameter', 'parameter_label', 'mode',
                                  'points', 'total_cells'))
_SWEEP_APPROVED_KEYS = frozenset(('format', 'phase', 'sweep_id', 'sweep_hash',
                                  'selected_indices', 'failure_policy', 'point_requests'))
_SWEEP_POINT_KEYS = frozenset(('index', 'label', 'proposal_hash', 'actual_shape',
                               'cell_count', 'warning_count', 'warnings'))
_SWEEP_CHANGE_KEYS = frozenset(('field', 'field_label', 'quote'))
_SWEEP_BASE_RUN_KEYS = frozenset(('number', 'job_id', 'row_version', 'expected_result_id', 'expected_sha256'))
_SWEEP_POINT_APPROVED_KEYS = frozenset(('proposal_hash', 'request_id', 'automatic'))
_SWEEP_PRESETS = frozenset(('air-2d', 'air-3d', 'shanghai-2d', 'shanghai-3d'))
_SWEEP_FIELDS = frozenset(('a_temperature', 'b_temperature', 'a_velocity', 'b_velocity',
                           'a_mass', 'b_mass', 'a_pressure', 'b_pressure', 'a_fluid',
                           'b_fluid', 'cell', 'wall', 'topology'))
_MAX_SAFE_INT = (1 << 53) - 1
_UNSAFE_TOKENS = ('sk-', 'bearer ', 'basic ', 'api_key', 'api-key', 'apikey', 'authorization:',
                  'reasoning_content', 'file:', '\\', ':/', '../', '/users/', '/home/',
                  '/tmp/', '/mnt/', '/var/', '/etc/', '/proc/', '/v1/runs/')


def _check_calibration(record, stage):
    from tm1.preprocess.desktop_hx import measurement_index_available

    if (not isinstance(record, dict) or record.get('policy_id') != 'desktop_hx_v1'
            or record.get('version') != 'CalibrationEvidence/v1' or record.get('stage') != stage
            or not _is_hex64(record.get('resources_sha256')) or not _is_hex64(record.get('config_sha256'))
            or not isinstance(record.get('overall'), dict)
            or not _is_hex64(record['overall'].get('evidence_sha256'))
            or not isinstance(record.get('sides'), dict) or set(record['sides']) != {'A', 'B'}):
        raise ValueError
    overall = record['overall']
    has_index = measurement_index_available()
    allowed_statuses = ('extrapolated', 'unverified', 'measured') if has_index else ('extrapolated', 'unverified')
    if overall.get('status') not in allowed_statuses or not isinstance(overall.get('reasons'), list):
        raise ValueError
    count = 0
    for side, s in record['sides'].items():
        if (not isinstance(s, dict) or not isinstance(s.get('drag'), dict)
                or s['drag'].get('mode') != 'experimental' or s['drag'].get('pressure_multiplier_applied') is not False
                or type(s['drag'].get('sK')) not in (float, int) or s['drag'].get('sF_mode') not in ('field', 'scalar')
                or type(s.get('resolved_u_mps')) not in (float, int) or type(s.get('measured_match')) is not bool
                or not isinstance(s.get('source_fluid'), str) or not isinstance(s.get('thermal'), dict)
                or not isinstance(s['thermal'].get('mode'), str)
                or s.get('fluid') == 'sco2' and (s['thermal']['mode'] != 'experimental' or type(s['thermal'].get('alpha')) not in (float, int))
                or not isinstance(s.get('reasons'), list)
                or any(not isinstance(r, dict) or r.get('side') != side or r not in overall['reasons']
                       or not isinstance(r.get('code'), str) or not isinstance(r.get('target'), str) for r in s['reasons'])):
            raise ValueError
        rid = s.get('campaign_record_id')
        if s['measured_match']:
            if not has_index or overall['status'] != 'measured' or s['reasons'] or type(rid) is not str or not rid.strip():
                raise ValueError
        elif rid is not None:
            raise ValueError
        if overall['status'] == 'measured' and (s['reasons'] or not s['measured_match'] or not rid):
            raise ValueError
        count += len(s['reasons'])
    if count != len(overall['reasons']):
        raise ValueError


def _is_hex64(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _is_safe_pos_int(value):
    return type(value) is int and 1 <= value <= _MAX_SAFE_INT


def _utf8_len(value):
    return len(value.encode('utf-8'))


def _check_sweep_base_run(ref):
    if not isinstance(ref, dict) or frozenset(ref) != _SWEEP_BASE_RUN_KEYS:
        raise ValueError
    if not _is_safe_pos_int(ref['number']) or not _is_safe_pos_int(ref['row_version']):
        raise ValueError
    jid = ref['job_id']
    if type(jid) is not str or not _UUID_RE.fullmatch(jid):
        raise ValueError
    exp_id = ref['expected_result_id']
    if exp_id is not None and (type(exp_id) is not str or not _UUID_RE.fullmatch(exp_id)):
        raise ValueError
    exp_sha = ref['expected_sha256']
    if exp_sha is not None and not _is_hex64(exp_sha):
        raise ValueError


def _check_sweep(payload, proposed_sweeps, approved_sweeps, used_reqs, sweep_point_slots):
    if payload.get('format') != 'Sweep/v1':
        raise ValueError
    phase = payload.get('phase')
    sweep_id = payload.get('sweep_id')
    sweep_hash = payload.get('sweep_hash')
    if type(sweep_id) is not str or not _UUID_RE.fullmatch(sweep_id) or not _is_hex64(sweep_hash):
        raise ValueError
    if phase == 'proposed':
        if frozenset(payload) != _SWEEP_PROPOSED_KEYS or sweep_id in proposed_sweeps:
            raise ValueError
        base_kind = payload['base_kind']
        base_preset = payload['base_preset']
        base_run = payload['base_run']
        if base_kind == 'preset':
            if base_preset not in _SWEEP_PRESETS or base_run is not None or payload['auto_grid'] is not True:
                raise ValueError
        elif base_kind == 'run':
            if base_preset is not None or payload['auto_grid'] is not False:
                raise ValueError
            _check_sweep_base_run(base_run)
        else:
            raise ValueError
        if (type(payload['base_label']) is not str or not 0 < _utf8_len(payload['base_label']) <= 64
                or not _safe_text(payload['base_label'])
                or payload['parameter'] not in _SWEEP_FIELDS
                or type(payload['parameter_label']) is not str
                or not 0 < _utf8_len(payload['parameter_label']) <= 32
                or not _safe_text(payload['parameter_label'])
                or payload['mode'] not in ('values', 'linspace')
                or not _is_safe_pos_int(payload['total_cells'])):
            raise ValueError
        base_changes = payload['base_changes']
        if type(base_changes) is not list or len(base_changes) > len(_SWEEP_FIELDS):
            raise ValueError
        seen_change_fields = set()
        for ch in base_changes:
            if not isinstance(ch, dict) or frozenset(ch) != _SWEEP_CHANGE_KEYS:
                raise ValueError
            if (ch['field'] not in _SWEEP_FIELDS
                    or ch['field'] == payload['parameter']
                    or ch['field'] in seen_change_fields
                    or type(ch['field_label']) is not str or not 0 < _utf8_len(ch['field_label']) <= 32
                    or not _safe_text(ch['field_label'])
                    or type(ch['quote']) is not str or not 0 < _utf8_len(ch['quote']) <= 64
                    or not _safe_text(ch['quote'])):
                raise ValueError
            seen_change_fields.add(ch['field'])
        points = payload['points']
        if type(points) is not list or not 2 <= len(points) <= 8:
            raise ValueError
        seen_hashes = set()
        point_hashes = []
        cell_sum = 0
        for expected_idx, pt in enumerate(points):
            if not isinstance(pt, dict):
                raise ValueError
            keys = _SWEEP_POINT_KEYS
            if 'calibration_evidence' in points[0]:
                keys = keys | {'calibration_evidence'}
                _check_calibration(pt.get('calibration_evidence'), 'prepared')
            if frozenset(pt) != keys:
                raise ValueError
            ph = pt['proposal_hash']
            label = pt['label']
            shape = pt['actual_shape']
            cells = pt['cell_count']
            warnings = pt['warnings']
            wcount = pt['warning_count']
            if (type(pt['index']) is not int or pt['index'] != expected_idx
                    or not _is_hex64(ph) or ph in seen_hashes
                    or type(label) is not str or not 0 < _utf8_len(label) <= 64 or not _safe_text(label)
                    or type(shape) is not list or len(shape) not in (2, 3)
                    or not all(_is_safe_pos_int(d) for d in shape)
                    or not _is_safe_pos_int(cells)
                    or type(warnings) is not list or type(wcount) is not int or wcount != len(warnings)
                    or any(type(w) is not str or _utf8_len(w) > 512 or not _safe_text(w) for w in warnings)):
                raise ValueError
            prod = 1
            for d in shape:
                prod *= d
            if prod != cells:
                raise ValueError
            cell_sum += cells
            seen_hashes.add(ph)
            point_hashes.append(ph)
        if cell_sum != payload['total_cells']:
            raise ValueError
        proposed_sweeps[sweep_id] = (sweep_hash, point_hashes)
    elif phase == 'approved':
        if frozenset(payload) != _SWEEP_APPROVED_KEYS or sweep_id in approved_sweeps:
            raise ValueError
        if sweep_id not in proposed_sweeps:
            raise ValueError
        expected_hash, point_hashes = proposed_sweeps[sweep_id]
        point_count = len(point_hashes)
        if sweep_hash != expected_hash:
            raise ValueError
        if payload['failure_policy'] not in ('stop_on_error', 'continue_on_error'):
            raise ValueError
        indices = payload['selected_indices']
        reqs = payload['point_requests']
        if type(indices) is not list or not 2 <= len(indices) <= point_count:
            raise ValueError
        if type(reqs) is not list or len(reqs) != len(indices):
            raise ValueError
        prev = -1
        seen_reqs = set()
        for idx, req_id in zip(indices, reqs):
            if type(idx) is not int or idx <= prev or idx >= point_count:
                raise ValueError
            if (type(req_id) is not str or not _UUID_RE.fullmatch(req_id)
                    or req_id in seen_reqs or req_id in used_reqs):
                raise ValueError
            seen_reqs.add(req_id)
            prev = idx
        for idx, req_id in zip(indices, reqs):
            sweep_point_slots[req_id] = point_hashes[idx]
        used_reqs.update(seen_reqs)
        approved_sweeps.add(sweep_id)
    else:
        raise ValueError


def _safe_text(text):
    if any((ord(c) < 32 or 127 <= ord(c) <= 159) and c not in '\t\n\r' for c in text):
        return False
    normalized = ' '.join(text.split()).lower()
    return not any(token in normalized for token in _UNSAFE_TOKENS)


def _check_compaction(payload, current_seq, prev_kept, evidence_seqs):
    if frozenset(payload) != _COMPACTION_KEYS:
        raise ValueError
    if payload['format'] != 'Compaction/v1':
        raise ValueError
    first_kept = payload['first_kept_seq']
    if type(first_kept) is not int or not prev_kept <= first_kept <= current_seq:
        raise ValueError
    tokens_before = payload['tokens_before']
    if type(tokens_before) is not int or tokens_before < 0:
        raise ValueError
    if payload['trigger'] not in ('auto', 'manual') or payload['mode'] not in ('llm_summary', 'deterministic_only'):
        raise ValueError
    summary = payload['summary']
    if type(summary) is not str or len(summary.encode('utf-8')) > 16384 or (summary and not _safe_text(summary)):
        raise ValueError
    ev_list = payload['evidence_seqs']
    if type(ev_list) is not list:
        raise ValueError
    prev_ev = 0
    for item in ev_list:
        if type(item) is not int or item <= prev_ev or item >= first_kept or item not in evidence_seqs:
            raise ValueError
        prev_ev = item
    return first_kept


def _compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')


def _payload_fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _scan(file, ident):
    previous = '0'*64
    seq = stamp = size = 0
    hidden = False
    title = None
    evidence_seqs = set()
    evidence, proposals, approvals = {}, {}, {}
    study_requests, study_jobs, receipts, study_attempts = set(), set(), set(), {}
    evidence_jobs = set()
    last_user = None
    prev_kept = 2
    proposed_sweeps = {}
    approved_sweeps = set()
    used_sweep_reqs = set()
    sweep_point_slots = {}
    seen_sweep_approved_reqs = set()
    bound_requests = set()
    bound_jobs = set()
    sweep_jobs = {}
    sealed_jobs = set()
    while line := file.readline(524290):
        size += len(line)
        if size > _LIMIT or len(line) > 524289:
            raise ValueError
        if not line.endswith(b'\n'):
            return 'truncated', None
        record = json.loads(line, object_pairs_hook=_payload_fields)
        event = record['event']
        version = event['schema_version']
        kind = event['kind']
        known_version = (5 if kind in _STUDY else 4 if kind == 'sweep'
                         else 3 if kind == 'compaction'
                         else 2 if kind in ('evidence', 'figure')
                         else 1 if kind in ('created', 'hidden', 'restored', 'user', 'assistant', 'proposal',
                                            'approved', 'tool', 'binding', 'error', 'cancelled', 'title')
                         else None)
        if type(version) is int and version > (known_version or 1):
            return 'newer', None
        fields = _FIELDS
        if kind in ('created', 'hidden', 'restored'):
            if kind != ('created' if not seq else 'restored' if hidden else 'hidden'):
                raise ValueError
        else:
            fields += ('payload',)
            if not seq or hidden or kind not in _STUDY and kind not in ('user', 'assistant', 'proposal', 'approved', 'tool',
                                                 'binding', 'compaction', 'sweep', 'error', 'cancelled',
                                                 'title', 'evidence', 'figure'):
                raise ValueError
            payload = json.loads(event['payload'], object_pairs_hook=_payload_fields)
            _compact(payload)
            if not isinstance(payload, dict):
                raise ValueError
            if kind in _STUDY:
                try:
                    if kind in ('study_evidence', 'qc_evidence'):
                        _evidence(kind, payload, ident, seq + 1)
                        if kind == 'study_evidence':
                            for col in payload['columns']:
                                ref = col['reference']['pick']['key']['ref']
                                binding = study_attempts.get((ref['study_id'], ref['attempt_id']))
                                if col['kind'] == 'adjoint':
                                    _ensure(binding is not None or payload['origin'] != 'binding')
                                    if binding:
                                        _ensure(binding['kind'] == 'adjoint'
                                                and binding['task_sha256'] == col['adjoint']['task_sha256'])
                                elif binding:
                                    _ensure(binding['kind'] != 'adjoint')
                        evidence[seq + 1] = (kind, payload)
                    elif kind == 'compaction_v2':
                        _ensure(payload['format'] == 'Compaction/v2' and 'evidence_seqs' not in payload)
                        refs = payload.pop('evidence_refs')
                        _ensure(type(refs) is list)
                        for r in refs:
                            _keys(r, 'seq kind id')
                            _ensure(_is_safe_pos_int(r['seq']))
                            source, data = evidence[r['seq']]
                            _ensure(r['kind'] == source and r['id'] == data['id'] and _is_hex64(r['id']))
                        compacted = dict(payload, format='Compaction/v1', evidence_seqs=[r['seq'] for r in refs])
                        prev_kept = _check_compaction(compacted, seq + 1, prev_kept, evidence)
                    elif kind == 'study_proposal':
                        _proposal(payload, ident, last_user)
                        proposals[seq + 1] = payload
                        last_user = None
                    elif kind == 'study_approved':
                        _schema(payload, 'StudyApproval')
                        req_id = payload['request_id']
                        _ensure(payload['automatic'] is False and payload['proposal_seq'] == seq
                                and req_id not in used_sweep_reqs and req_id not in study_requests)
                        _ensure(all(payload[k] == proposals[seq][k] for k in ('study_proposal_hash', 'task_sha256')))
                        study_requests.add(req_id)
                        used_sweep_reqs.add(req_id)
                        approvals[seq + 1] = payload
                    else:
                        _schema(payload, 'StudyBinding')
                        a = approvals[payload['approval_seq']]
                        temp = payload['kind'] == 'preview'
                        job = payload['job_id']
                        _ensure(payload['kind'] == proposals[a['proposal_seq']]['kind']
                                and (payload['kind'] != 'adjoint'
                                     or payload['study_id'] != proposals[a['proposal_seq']]['source_refs'][0]['study_id'])
                                and all(payload[k] == a[k] for k in ('request_id', 'task_sha256', 'study_proposal_hash'))
                                and all((payload[k] is None) == temp for k in ('study_id', 'attempt_id'))
                                and job not in bound_jobs | evidence_jobs | study_jobs and payload['approval_seq'] not in receipts)
                        if not temp:
                            attempt = (payload["study_id"], payload["attempt_id"])
                            _ensure(attempt not in study_attempts)
                            study_attempts[attempt] = payload
                        study_jobs.add(job)
                        receipts.add(payload['approval_seq'])
                except (ProtocolError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError) as exc:
                    raise ValueError from exc
            elif kind == 'user':
                last_user = (seq + 1, payload.get('text'))
            elif kind == 'assistant' and 'segments' in payload:
                try:
                    _segments(payload['segments'], evidence)
                except (KeyError, TypeError, AttributeError, IndexError) as exc:
                    raise ValueError from exc
            elif kind == 'figure' and 'evidence_seq' in payload:
                source = payload['evidence_seq']
                if (not _is_safe_pos_int(source) or source not in evidence_seqs
                        or payload.get('fact_set_id') != evidence[source][1].get('id')):
                    raise ValueError
            elif kind == 'evidence':
                evidence[seq + 1] = (kind, payload)
                if 'thread_id' in payload and (payload['thread_id'] != ident or not _is_safe_pos_int(payload.get('seq'))
                                               or payload['seq'] != seq + 1):
                    raise ValueError
                for source in payload.get('runs', ()):
                    if isinstance(source, dict) and isinstance(source.get("job_id"), str):
                        evidence_jobs.add(source["job_id"])
                    if isinstance(source, dict) and source.get('job_id') in study_jobs:
                        raise ValueError
                    if isinstance(source, dict) and 'calibration_evidence' in source:
                        _check_calibration(source['calibration_evidence'], 'solved')
                if payload.get('origin') == 'binding':
                    runs = payload.get('runs')
                    if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], dict):
                        raise ValueError
                    run = runs[0]
                    job = run.get('job_id')
                    if job in sweep_jobs and (job in sealed_jobs or run.get('number') != sweep_jobs[job]
                                              or not _is_safe_pos_int(run.get('number'))
                                              or payload.get('format') != 'FactSet/v1'
                                              or payload.get('thread_id') != ident or payload.get('seq') != seq + 1
                                              or not _is_hex64(payload.get('id'))):
                        raise ValueError
                    sealed_jobs.add(job)
                evidence_seqs.add(seq + 1)
                if not title and payload.get('origin') == 'local':
                    title = '工况对比'
            elif kind == 'compaction':
                prev_kept = _check_compaction(payload, seq + 1, prev_kept, evidence_seqs)
            elif kind == 'approved':
                req_id = payload.get('request_id')
                if req_id in study_requests:
                    raise ValueError
                if type(req_id) is str:
                    if req_id in sweep_point_slots:
                        if (frozenset(payload) != _SWEEP_POINT_APPROVED_KEYS
                                or payload['proposal_hash'] != sweep_point_slots[req_id]
                                or payload['automatic'] is not False
                                or req_id in seen_sweep_approved_reqs):
                            raise ValueError
                        seen_sweep_approved_reqs.add(req_id)
                    used_sweep_reqs.add(req_id)
            elif kind == 'binding':
                req_id, job = payload.get('request_id'), payload.get('job_id')
                if job in sweep_jobs or job in study_jobs or req_id in study_requests:
                    raise ValueError
                if req_id in sweep_point_slots:
                    if (req_id not in seen_sweep_approved_reqs or req_id in bound_requests
                            or frozenset(payload) != {'request_id', 'job_id', 'number'}
                            or not _is_safe_pos_int(payload['number']) or type(job) is not str
                            or not _UUID_RE.fullmatch(job) or job in bound_jobs or job in sealed_jobs):
                        raise ValueError
                    sweep_jobs[job] = payload['number']
                bound_requests.add(req_id)
                bound_jobs.add(job)
                used_sweep_reqs.add(req_id)
            elif kind == 'sweep':
                _check_sweep(payload, proposed_sweeps, approved_sweeps, used_sweep_reqs, sweep_point_slots)
            elif kind == 'title':
                title = payload['text']
                if type(title) is not str or not 0 < len(title) <= 36 or any(
                        ord(c) < 32 or 127 <= ord(c) <= 159 for c in title):
                    raise ValueError
        expected_version = (5 if kind in _STUDY else 4 if kind == 'sweep'
                            else 3 if kind == 'compaction'
                            else 2 if kind in ('evidence', 'figure')
                            else 1)
        if (type(version) is not int or version != expected_version or tuple(record) != ('event', 'hash')
                or tuple(event) != fields or event['thread_id'] != ident
                or type(event['seq']) is not int or event['seq'] != seq + 1
                or type(event['utc_ms']) is not int or not stamp <= event['utc_ms'] <= 8_640_000_000_000_000
                or event['prev_hash'] != previous
                or _compact(record) + b'\n' != line):
            raise ValueError
        previous = hashlib.sha256(_compact(event)).hexdigest()
        if previous != record['hash']:
            raise ValueError
        hidden = kind == 'hidden'
        stamp = event['utc_ms']
        seq += 1
    if not seq:
        raise ValueError
    return 'ok', (stamp, hidden, seq, previous, title)


def _row(root, final, folder):
    ident = folder.name
    try:
        with ExitStack() as pins:
            _pin_members(pins, root, final, folder, ('thread.jsonl',))
            with (folder/'thread.jsonl').open('rb') as file:
                health, data = _scan(file, ident)
    except (OSError, ProtocolError):
        health, data = 'unavailable', None
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        health, data = 'corrupt', None
    stamp, hidden, seq, digest, title = data or (0, False, 0, '', None)
    # Derive the title. Never project arbitrary text from a damaged record.
    return (ident, title or f'新报告 · {ident[:8]}', stamp, 'active' if title else 'blank' if data else 'readonly',
            int(hidden), seq, health, digest)


def _item(row):
    return dict(zip(_COLUMNS, row, strict=True), hidden=bool(row[4]))


def open_thread(service, *, id, expected_hash=None):
    """Verify only the selected journal. The list index cannot authorize a read."""
    ident = _require_uuid(id, 'params.id')
    if expected_hash is not None and not _is_hex64(expected_hash):
        raise ProtocolError(-32602, 'protocol.invalid_arguments', '报告摘要无效。', path='params.expected_hash')
    history = service.history
    folder = history.root/'v1'/'threads'/ident
    item = _item(_row(history.root, history._root_final_path, folder))
    if item['health'] != 'ok':
        raise ProtocolError(-32000, 'thread.' + item['health'], '无法核验报告日志。')
    if expected_hash is not None and item['hash'] != expected_hash:
        raise ProtocolError(-32000, 'thread.stale', '报告已变更，请刷新后重试。')
    return item


def _read_index(root, final, path):
    if not os.path.lexists(path):
        return None
    with ExitStack() as pins:
        _pin_members(pins, root, final, path.parent, (path.name,))
        if not 100 <= path.stat().st_size <= _LIMIT:
            raise ValueError
        data = path.read_bytes()
    # Never execute a disk schema in a connection that can write to this workspace.
    with closing(sqlite3.connect(':memory:')) as db:
        db.deserialize(data)
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        if db.execute('PRAGMA user_version').fetchone()[0] > 1:
            raise ProtocolError(-32000, 'thread.newer', '报告索引来自更高版本，请升级后打开。')
        if (db.execute('PRAGMA quick_check(1)').fetchone() != ('ok',)
                or db.execute("SELECT sql FROM sqlite_schema WHERE type='table'").fetchall() != [(_SCHEMA,)]):
            raise ValueError
        return db.execute('SELECT * FROM threads ORDER BY utc_ms DESC,id LIMIT 10001').fetchall()


def _save(path, rows):
    with closing(sqlite3.connect(':memory:')) as db, db:
        db.execute('PRAGMA user_version=1')
        db.execute(_SCHEMA)
        db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)', rows)
        db.commit()
        data = db.serialize()
    temp = path.with_name(f'threads-{uuid4()}.tmp')
    with temp.open('xb') as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temp, path)


def list_threads(root, final):
    """Keep the exclusive scan lock until the index contains the same journal heads."""
    v1 = root/'v1'
    logs = v1/'threads'
    index = v1/'threads.sqlite3'
    with ExitStack() as pins:
        _pin_members(pins, root, final, v1, ())
        logs.mkdir(exist_ok=True)
        _ensure_local_subtree(root, logs)
        _pin_members(pins, root, final, logs, ())
        if os.name == 'nt':
            import msvcrt

            # Pair with Rust File::lock_shared. Hold only during local scan and index publication.
            barrier = logs / '.journal.lock'
            if os.path.lexists(barrier):
                from .history_store import _require_local_regular_file
                _require_local_regular_file(root, barrier)
            lock = pins.enter_context(barrier.open('a+b'))
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        rows = []
        for folder in logs.iterdir():
            if _UUID_RE.fullmatch(folder.name):
                rows.append(_row(root, final, folder))
                if len(rows) > 10000:
                    raise ProtocolError(-32000, 'thread.limit', '本机报告数超过上限。')
        rows.sort(key=lambda r: (-r[2], r[0]))
        rebuilt = False
        try:
            cached = _read_index(root, final, index)
        except ProtocolError:
            raise
        except (sqlite3.DatabaseError, ValueError):
            index.rename(v1/f'threads-corrupt-{uuid4()}.sqlite3')
            cached = None
        if cached != rows:
            _save(index, rows)
            rebuilt = cached is None
        else:
            rows = cached
        return {'items': [_item(row) for row in rows], 'rebuilt': rebuilt}


_STUDY = {"study_evidence", "qc_evidence", "study_proposal", "study_approved", "study_binding", "compaction_v2"}


def _ensure(value):
    if not value:
        raise ValueError


def _keys(obj, keys):
    _ensure(type(obj) is dict and obj.keys() == set(keys.split()))


def _schema(obj, name):
    from .study_protocol import validate
    validate(obj, name, "evidence")


def _reference(ref):
    _schema(ref, "StudyReference")
    p = ref["pick"]
    screen = p["grid"] == "screening"
    _ensure(screen == (p["variant"] == "screening"))
    _ensure(all((ref[k] is None) == screen for k in ("result_id", "result_sha256", "metrics_sha256")))
    return screen


def _metrics(c, expected, qc=False):
    import math
    _ensure(type(c["metrics"]) is dict)
    for k, m in c["metrics"].items():
        _keys(m, "unit value status")
        _ensure(m["unit"] == expected[k])
        x = m["value"]
        _ensure((m["status"] == "available" and type(x) in (float, int) and math.isfinite(x))
                or (m["status"] in ("unsupported", "insufficient_data", "invalid") and x is None))
        if qc:
            _ensure(x == c["continuous_topology" if k == "unresolved_boxes" else "wall"][k])


def _codes(values):
    _ensure(type(values) is list and len(values) <= 64)
    for code in values:
        _ensure(type(code) is str and re.fullmatch("[a-zA-Z0-9_]{1,64}", code))


def _adjoint_column(c):
    import math
    from tm1.applications.optimization.adjoint_design import adjoint_certification
    from .study_protocol import ADJOINT_REPORT_FORMAT, LIMITS
    from .study_report_facts import ADJOINT_UNITS, seal

    a, ref = c["adjoint"], c["reference"]
    key = ref["pick"]["key"]
    _keys(a, "format role source source_step task_sha256 control_sha256 sampled_sha256 control_shape "
          "control_ranges_mm sampled_ranges_mm states comparison trace official design_reasons "
          "calibration_warnings qc_warnings qc_failures qc_unresolved")
    _ensure(a["format"] == ADJOINT_REPORT_FORMAT and a["source"] == "official"
            and c["dimension"] == 3 and c["policy"] == "desktop_hx_v1"
            and (c["condition"], c["grid"], c["variant"]) == ("base", "coarse", "field")
            and key["index"] in (0, 1) and a["role"] == ("baseline", "candidate")[key["index"]]
            and all(_is_hex64(a[k + "_sha256"]) for k in ("task", "control", "sampled")))
    _schema(a["control_shape"], "Grid")
    _ensure(all(2 <= n <= min(m, LIMITS["control_axis"]) for n, m in zip(a["control_shape"], c["actual_shape"]))
            and 2 * math.prod(a["control_shape"]) <= LIMITS["decision_dim"]
            and math.prod(c["actual_shape"]) <= LIMITS["adjoint_max_cells"])
    for ranges in (a["control_ranges_mm"], a["sampled_ranges_mm"]):
        _schema(ranges, "Range[]")
        _ensure(len(ranges) == 2 and all(0 < lo <= hi for lo, hi in ranges))
    trace = a["trace"]
    _keys(trace, "source accepted_steps evaluations max_replay_defect max_linear_residual")
    _schema(a["source_step"], "I")
    _ensure(trace["source"] == "geometry_surrogate_v1"
            and _is_safe_pos_int(trace["accepted_steps"]) and trace["accepted_steps"] <= LIMITS["adjoint_max_steps"]
            and _is_safe_pos_int(trace["evaluations"])
            and trace["accepted_steps"] < trace["evaluations"] <= LIMITS["adjoint_max_evaluations"]
            and a["source_step"] == (trace["accepted_steps"] if key["index"] else 0))
    for k in ("max_replay_defect", "max_linear_residual"):
        _schema(trace[k], "F")
        _ensure(trace[k] >= 0)
    _schema(a["states"], "AdjointStates")
    for k in ("calibration_warnings", "qc_warnings", "qc_failures", "qc_unresolved"):
        _codes(a[k])
    qc = a["states"]["qc"]
    _ensure(bool(a["qc_failures"]) == (qc == "fail")
            and (qc in ("fail", "unresolved") or not a["qc_unresolved"] and bool(a["qc_warnings"]) == (qc == "warn")))
    pair = a["official"]
    _keys(pair, "baseline candidate")
    _ensure(pair["baseline"]["result_id"] != pair["candidate"]["result_id"])
    for item in pair.values():
        _keys(item, "row_sha256 result_id metrics inlet_mass_kg_s qualification calibration_evidence")
        _schema(item["row_sha256"], "H")
        _schema(item["result_id"], "ID")
        _schema(item["metrics"], dict.fromkeys(ADJOINT_UNITS, "F"))
        _schema(item["inlet_mass_kg_s"], dict(A="P", B="P"))
        _schema(item["calibration_evidence"], dict(overall=dict(status="unverified|measured|extrapolated",
                                                               evidence_sha256="H")))
        q = item["qualification"]
        _keys(q, "physical design")
        _schema(q["physical"], dict(passed="B", status="passed|failed"))
        _ensure(q["physical"]["passed"] is (q["physical"]["status"] == "passed"))
        design = q["design"]
        _keys(design, "status eligible reasons")
        _schema(design["status"], "eligible|rejected|unverified")
        _codes(design["reasons"])
        _ensure(design["eligible"] is (design["status"] == "eligible")
                and (design["status"] == "unverified" or bool(design["reasons"]) != design["eligible"]))
    selected = pair[a["role"]]
    cal = selected["calibration_evidence"]["overall"]
    gate = selected["qualification"]["design"]
    _ensure(selected["row_sha256"] == key["row_sha256"] and selected["result_id"] == ref["result_id"]
            and all(c["calibration_evidence"][k] == v for k, v in cal.items())
            and c["reasons"] == gate["reasons"] and c["eligibility"] == gate["status"]
            and c["physics_ok"] is selected["qualification"]["physical"]["passed"])
    expected = dict(selected["metrics"], Q=abs(selected["metrics"]["Q_adv_A"]),
                    **{"mass_flow_" + s: n for s, n in selected["inlet_mass_kg_s"].items()})
    _ensure(all(c["metrics"][k]["value"] == n for k, n in expected.items()))
    cert = adjoint_certification(**pair, pressure_factor=a["comparison"]["pressure_factor"], qc=qc)
    _ensure(a["states"] == cert["states"] and a["design_reasons"] == cert["design"]["reasons"]
            and seal(a["comparison"]) == seal(cert["comparison"]))


def _column(c):
    from .study_report_facts import ADJOINT_UNITS, SCREEN, units
    adjoint = c["kind"] == "adjoint"
    _keys(c, "reference integrity kind condition grid variant dimension actual_shape axes_sha256 topology geometry "
          "ports inlets policy resources_sha256 formula_version settings_sha256 build_sha256 converged physics_ok "
          "applicability_ok eligibility calibration_evidence smoothness_checks metrics reasons"
          + (" adjoint" if adjoint else ""))
    screen = _reference(c["reference"])
    pick = c["reference"]["pick"]
    _ensure(c["condition"] == pick["condition_id"] and c["grid"] == pick["grid"] and c["variant"] == pick["variant"])
    for k, ty in (("kind", "quick|parametric|continuous|adjoint"), ("topology", "Topo"), ("geometry", "ReportGeometry"),
                  ("ports", "ReportPorts"), ("inlets", "ReportInlets"), ("settings_sha256", "H"), ("build_sha256", "H"),
                  ("smoothness_checks", "ReportSmoothness?"), ("policy", "desktop_hx_v1|cfd_smooth")):
        _schema(c[k], ty)
    _ensure(type(c["reasons"]) is list and type(c["dimension"]) is int and c["dimension"] in (2, 3))
    for reason in c["reasons"]:
        _schema(reason, "S")
    if c["smoothness_checks"] is not None:
        _ensure(c["kind"] in ("continuous", "adjoint") and c["smoothness_checks"])
    for inlet in c["inlets"].values():
        _ensure((inlet["control"] == "mass") == (inlet["mass_flow_kg_s"] is not None))
    flags = [c[k] for k in ("converged", "physics_ok", "applicability_ok")]
    if screen:
        _ensure(c["integrity"] == "screening_verified" and c["kind"] == "quick" and c["eligibility"] == "unverified"
                and c["actual_shape"] is c["axes_sha256"] is None and all(x is None for x in flags))
        _metrics(c, {"screening_" + k: u for k, u in SCREEN.items()})
    else:
        _ensure(c["integrity"] == "result_verified" and _is_hex64(c["axes_sha256"])
                and type(c["actual_shape"]) is list and len(c["actual_shape"]) == c["dimension"]
                and all(_is_safe_pos_int(n) for n in c["actual_shape"]) and type(flags[0]) is bool
                and all(x is None or type(x) is bool for x in flags)
                and c["eligibility"] in ("eligible", "unverified", "rejected")
                and (c["eligibility"] != "eligible" or all(flags)))
        expected = units(c["dimension"])
        if adjoint:
            expected.update(ADJOINT_UNITS, mass_flow_A="kg/s", mass_flow_B="kg/s")
        _metrics(c, expected)
        _ensure({"Q", "dP_A", "dP_B", "T_out_A", "T_out_B", "energy_imbalance_rel"} <= c["metrics"].keys())
    cal = c["calibration_evidence"]
    if screen or c["policy"] != "desktop_hx_v1":
        _ensure(cal is c["resources_sha256"] is c["formula_version"] is None)
    else:
        from tm1.preprocess.desktop_hx import measurement_index_available
        _schema(cal, "ReportCalibration")
        _ensure(cal["config_sha256"] == c["reference"]["config_sha256"])
        _ensure(all(cal[k] == c[k] for k in ("resources_sha256", "formula_version")))
        for side in "AB":
            s = cal[side]
            _ensure(s["fluid"] == c["inlets"][side]["type"] and s["resolved_u_mps"] == c["inlets"][side]["u_mps"]
                    and s["measured_match"] == (s["campaign_record_id"] is not None))
            _ensure((cal["status"] == "measured") == s["measured_match"])
            if cal["status"] == "measured":
                _ensure(measurement_index_available() and s["measured_match"] and not s["reason_count"])
    if adjoint:
        _adjoint_column(c)


def _comparison(diff, columns):
    import math
    _keys(diff, "format grouped_only baseline rows design_eligible changed_factors")
    keys = ("grid dimension condition ports inlets policy resources_sha256 formula_version settings_sha256 "
            "actual_shape build_sha256 topology geometry variant axes_sha256").split()
    base = columns[0]
    changed = {k for k in keys if any(c[k] != base[k] for c in columns)}
    def calibration(c):
        a = c["calibration_evidence"] or {}
        return (a.get("status"), *(a.get(s, {}).get(k) for s in "AB" for k in (
            "source_fluid", "thermal", "sF_mode", "measured_match")))
    if any(calibration(c) != calibration(base) for c in columns):
        changed.add("calibration")
    if any({k: m["unit"] for k, m in c["metrics"].items()} !=
           {k: m["unit"] for k, m in base["metrics"].items()} for c in columns):
        changed.add("units")
    grouped = bool(changed - {"topology", "geometry", "variant", "axes_sha256"})
    design = not grouped and all(c["eligibility"] == "eligible" for c in columns)
    _ensure(diff["format"] == "StudyComparison/v1" and diff["grouped_only"] is grouped
            and diff["design_eligible"] is design and diff["changed_factors"] == sorted(changed))
    if grouped:
        _ensure(diff["baseline"] is None and diff["rows"] == [])
        return
    _ensure(type(diff["baseline"]) is int and diff["baseline"] == 0 and type(diff["rows"]) is list)
    for i, (r, c) in enumerate(zip(diff["rows"], columns, strict=True)):
        _keys(r, "column delta pec")
        _ensure(type(r["column"]) is int and r["column"] == i and r["delta"].keys() == c["metrics"].keys())
        for k, v in r["delta"].items():
            a, b = c["metrics"][k]["value"], base["metrics"][k]["value"]
            d = None if a is None or b is None else float(a) - float(b)
            _ensure(v is None if d is None or not math.isfinite(d) else type(v) is float and v == d)
        if base["eligibility"] != "eligible" or c["eligibility"] != "eligible":
            _ensure(r["pec"] is None)
            continue
        _keys(r["pec"], "A B")
        for side in "AB":
            m = r["pec"][side]
            _keys(m, "unit status value reason")
            _ensure(m["unit"] == "1" and type(m["reason"]) is str)
            values = [src["metrics"].get(k + side, {}).get("value") for src in (base, c) for k in ("Nu_", "f_D_")]
            if all(v is not None and v > 0 for v in values):
                n0, f0, n, f = values
                ratio = (n/n0) / math.cbrt(f/f0) if f/f0 else float("inf")
                if math.isfinite(ratio) and ratio > 0:
                    _ensure(m["status"] == "available" and type(m["value"]) is float
                            and math.isclose(ratio, m["value"], rel_tol=1e-14))
                    continue
            _ensure(m["status"] == "unavailable" and m["value"] is None)


def _evidence(kind, p, ident, seq):
    from .study_report_facts import WALL, seal
    _ensure(p["thread_id"] == ident and type(p["seq"]) is int and p["seq"] == seq
            and p["id"] == seal({k: v for k, v in p.items() if k != "id"}) and len(_compact(p)) <= 128*1024)
    if kind == "study_evidence":
        _keys(p, "format id thread_id seq origin columns comparison")
        _ensure(p["format"] == "StudyFactSet/v1" and type(p["columns"]) is list)
        cols = p["columns"]
        for i, c in enumerate(cols):
            _column(c)
            _ensure(all(c["reference"] != x["reference"] for x in cols[:i]))
        if p["origin"] == "get_study_summary":
            _ensure(len(cols) == 2 and [c["adjoint"]["role"] for c in cols] == ["baseline", "candidate"]
                    and cols[0]["reference"]["pick"]["key"]["ref"] == cols[1]["reference"]["pick"]["key"]["ref"])
        if p["origin"] in ("compare_study_candidates", "get_study_summary"):
            _ensure(2 <= len(cols) <= 4)
            for i, c in enumerate(cols):
                for other in cols[:i]:
                    if (c["kind"] == "adjoint"
                            and c["reference"]["pick"]["key"]["ref"] == other["reference"]["pick"]["key"]["ref"]):
                        _ensure(c["adjoint"]["role"] != other["adjoint"]["role"]
                                and all(c["adjoint"][k] == other["adjoint"][k] for k in (
                                    "task_sha256", "official", "states", "comparison", "trace", "control_shape")))
            _comparison(p["comparison"], cols)
        else:
            _ensure(len(cols) == 1 and p["comparison"] is None
                    and (p["origin"] in ("binding", "promotion", "get_study_candidate")
                         or p["origin"] == "inspect_geometry_qc" and cols[0]["kind"] == "adjoint"))
        return
    _keys(p, "format id thread_id seq origin reference source_sha256 phase_plan_sha256 plan_sha256 qc_sha256 "
          "policy_sha256 domain_mm sample coverage state wall continuous_topology distortion openings failures "
          "unresolved export_allowed metrics")
    _reference(p["reference"])
    _ensure(p["format"] == "QcFactSet/v1" and p["origin"] in ("promotion", "binding", "inspect_geometry_qc")
            and type(p["export_allowed"]) is bool and p["sample"]["route"] == "phase_v2"
            and all(_is_hex64(p[k + "_sha256"]) for k in ("source", "phase_plan", "plan", "qc", "policy")))
    for k, ty in (("domain_mm", "P[]"), ("sample", "Sample"), ("coverage", "full_voxel|screening|unresolved"),
                  ("state", "pass|warn|fail|unresolved"),
                  ("wall", "ReportWall"), ("continuous_topology", "ReportTopology"), ("distortion", "ReportDistortion")):
        _schema(p[k], ty)
    for key in ("openings", "failures", "unresolved"):
        _ensure(type(p[key]) is list)
        for x in p[key]:
            _schema(x, "ReportOpening" if key == "openings" else "Name")
            if key != "openings":
                _ensure(re.fullmatch("[a-zA-Z0-9_]+", x))
    if p["export_allowed"]:
        _ensure(p["continuous_topology"]["certified"] is True and p["state"] in ("pass", "warn")
                and not p["failures"] and not p["unresolved"])
    pair = p["wall"]["clearance_pair_mm"]
    _ensure(len(p["domain_mm"]) == 3 and (pair is None or len(pair) == 2 and all(len(a) == 3 for a in pair))
            and all(p["wall"][k] is None or len(p["wall"][k]) == 3 for k in ("worst_xyz_mm", "min_normal_xyz_mm")))
    _ensure(len(p["metrics"]) == 5)
    _metrics(p, dict(dict.fromkeys(WALL, "mm"), unresolved_boxes="1"), True)


def _study_assignment(g, kind):
    from .study_report_facts import seal
    labels = dict(fine_grid="精网格", counts="采样", min_wall_mm="最小壁厚", n_init="初始点", n_iter="迭代次数",
                  q_batch="批量", seed="种子", method="方法", topology="拓扑", temperature="入口温度",
                  pressure="入口压力", mass_flow="质量流量", pressure_limit="压降上限", Q_W="换热量")
    fields = {
        "preview": ("counts", "min_wall_mm"), "fine": ("fine_grid",), "quick_verify": ("fine_grid",),
        "quick": ("temperature", "pressure", "mass_flow", "pressure_limit", "Q_W"),
    }
    field, condition, side = g["field"], g["condition"], g["side"]
    _ensure(field in fields.get(kind, ("n_init", "n_iter", "q_batch", "seed", "method", "topology",
                                       "temperature", "pressure", "mass_flow")))
    per_side = field in ("temperature", "pressure", "mass_flow", "pressure_limit")
    _ensure(side in ("A", "B") if per_side else side is None)
    _ensure(isinstance(condition, str) if per_side or field == "Q_W" else condition is None)
    prefix = (f"工况{condition} " if condition else "") + (f"{side}侧" if side else "")
    quote = g["quote"]
    _ensure(quote == quote.strip() and 0 < len(quote.encode()) <= 96)
    name, raw = re.split("[=＝]", quote, maxsplit=1)
    _ensure(name.strip() in (prefix + labels[field], prefix + field))
    raw = raw.strip()
    unit = "1"
    if field in ("fine_grid", "counts"):
        dims = re.split("[x×X]", raw)
        _ensure(len(dims) == 3 and all(re.fullmatch(r"[+]?[0-9]+", n.strip()) for n in dims))
        parsed, unit = list(map(int, dims)), "cells"
    elif field in ("method", "topology"):
        _ensure(raw in (("sobol", "qlognei", "qlognehvi") if field == "method" else ("Diamond", "Gyroid")))
        parsed = raw
    elif field in ("n_init", "n_iter", "q_batch", "seed"):
        _ensure(re.fullmatch(r"[+]?[0-9]+", raw))
        parsed = int(raw)
    else:
        number, suffix = re.fullmatch(r"([+0-9.-]+)\s*(.+)", raw).groups()
        x = float(number)
        if field == "pressure_limit":
            _ensure(suffix == "%")
            parsed = x / 100.0
        elif field == "temperature" and suffix in ("℃", "°C"):
            parsed, unit = x + 273.15, "K"
        elif field == "pressure":
            parsed, unit = x * {"Pa": 1., "kPa": 1e3, "MPa": 1e6}[suffix], "Pa"
        else:
            parsed, unit = x, dict(min_wall_mm="mm", mass_flow="kg/s", Q_W="W", temperature="K")[field]
            _ensure(suffix == unit)
        _ensure(parsed > 0)
    _ensure(seal(parsed) == seal(g["value"]) and unit == g["unit"])


def _proposal(p, ident, last_user):
    from .study_report_facts import adjoint_cost, seal
    from .study_protocol import report_task
    # Restore bundled release notes only for executable validation and the task digest.
    from copy import deepcopy
    task = deepcopy(p["task"])
    for cfg in (task.get("base", {}).get("config"), task.get("template_config")):
        if cfg is None:
            continue
        from dataclasses import asdict
        from tm1.physical_models.nu_correlations import sco2_effective_nu_config
        _schema(cfg, "ReportConfig")
        resource = asdict(sco2_effective_nu_config())
        _ensure(cfg["sco2_nu"] == {k: v for k, v in resource.items() if k not in ("source", "applicability")})
        cfg["sco2_nu"] = resource
    _keys(p, "format thread_id user_seq user_sha256 source_refs base_sha256 kind task task_sha256 grounding "
          "compute_sha256 engine_sha256 resources_sha256 cost warnings study_proposal_hash")
    _ensure(p["format"] == "StudyProposal/v1" and p["thread_id"] == ident and _is_safe_pos_int(p["user_seq"])
            and last_user is not None and p["user_seq"] == last_user[0] and p["kind"] == p["task"]["kind"]
            and p["study_proposal_hash"] == seal({k: v for k, v in p.items() if k != "study_proposal_hash"})
            and p["task_sha256"] == seal(task) and p["user_sha256"] == hashlib.sha256(last_user[1].encode()).hexdigest()
            and all(_is_hex64(p[k + "_sha256"]) for k in ("base", "compute", "engine", "resources"))
            and p["warnings"] == ["未列出的参数沿用所选研究，请逐项核对。"])
    _schema(task, "Task")
    report_task(task)
    _ensure(_is_safe_pos_int(p["cost"]["threads"]))
    search = task.get("search")
    if p["kind"] == "adjoint":
        _ensure(p["grounding"] == [] and p["base_sha256"] == p["task_sha256"]
                and seal(p["cost"]) == seal(dict(adjoint_cost(task), threads=p["cost"]["threads"])))
    else:
        _keys(p["cost"], "threads evaluations")
        _ensure(p["cost"]["evaluations"] is None if not search else
                _is_safe_pos_int(p["cost"]["evaluations"]) and p["cost"]["evaluations"]
                == search["n_init"] + search["n_iter"] * search["q_batch"])
    _ensure(type(p["source_refs"]) is list and len(p["source_refs"]) == 1)
    source = p["source_refs"][0]
    if p["kind"] in ("fine", "quick_verify", "preview"):
        _reference(source)
        if p["kind"] == "preview":
            base = dict(kind="preview", source=dict(kind="candidate", pick=source["pick"]),
                        sample=dict(route="phase_v2", sampling="boundaries"))
        elif p["kind"] == "quick_verify":
            base = dict(kind="quick_verify", key=source["pick"]["key"], coarse_grid=None, fine_grid=None)
        else:
            base = dict(kind="fine", key=source["pick"]["key"],
                        recommendation_revision=task["recommendation_revision"], fine_grid=None)
        _ensure(seal(base) == p["base_sha256"])
    else:
        _schema(source, "Ref")
    text = last_user[1].encode()
    _ensure(type(p["grounding"]) is list and len(p["grounding"]) <= 12)
    seen = set()
    rest = last_user[1]
    for g in p["grounding"]:
        _keys(g, "field quote start end condition side value unit")
        _ensure(type(g["start"]) is int and type(g["end"]) is int and 0 <= g["start"] < g["end"] <= len(text)
                and text[g["start"]:g["end"]] == g["quote"].encode() and text.count(g["quote"].encode()) == 1)
        _study_assignment(g, p["kind"])
        rest = rest.replace(g["quote"], "", 1)
        key = g["field"], g["condition"], g["side"]
        _ensure(key not in seen)
        seen.add(key)
        field, condition, side = key
        if field in ("counts", "min_wall_mm"):
            value = task["sample"][field]
            base["sample"][field] = value
        elif field in ("method", "seed", "q_batch", "n_init", "n_iter"):
            value = task["search"][field]
        elif field in ("fine_grid", "topology"):
            value = task[field]
            if field == "fine_grid":
                base[field] = value
        elif task["kind"] == "quick":
            row, = (r for r in task["cases"] if str(r["case"]) == condition)
            s = {"A": "hot", "B": "cold", None: None}[side]
            value = row[dict(Q_W="Q_W", temperature=f"T_in_{s}_K", pressure=f"P_in_{s}_Pa",
                             mass_flow=f"mdot_{s}_kg_s", pressure_limit=f"dP_{s}_limit_frac")[field]]
        else:
            row, = (r for r in task["conditions"] if r["condition_id"] == condition)
            value = row[dict(temperature=f"T_in_{side}_K", pressure=f"P_in_{side}_Pa",
                             mass_flow=f"mass_flow_{side}_kg_s")[field]]
        _ensure(seal(value) == seal(g["value"]))
    label = dict(quick="快速选型", continuous="连续优化", parametric="参数化优化", adjoint="伴随优化", fine="精网格复核",
                 quick_verify="精网格复核", preview="离线预览")[p["kind"]]
    prefix = "pick" if p["kind"] in ("preview", "fine", "quick_verify") else "study"
    if prefix == "pick":
        _ensure(seal(base) == seal(task))
    _ensure(re.fullmatch(r"\s*请*\s*(?:提议)*\s*" + label + r"\s*" + prefix + r"[1-4][\s，,；;。:：]*", rest))


def _segments(parts, evidence):
    _ensure(type(parts) is list and len(parts) <= 258)
    for part in parts:
        _ensure(type(part) is dict and len(part) == 1)
        if type(part.get("text")) is str:
            continue
        r = part["reference"]
        _keys(r, "seq fact_set_id column metric")
        _ensure(_is_safe_pos_int(r["seq"]) and type(r["column"]) is int and r["column"] >= 0)
        kind, data = evidence[r["seq"]]
        _ensure(r["fact_set_id"] == data["id"])
        cols = {"evidence": data.get("runs"), "study_evidence": data.get("columns"), "qc_evidence": [data]}[kind]
        _ensure(r["column"] < len(cols))
        col = cols[r["column"]]
        key = r["metric"]
        if kind == "evidence" and key in ("u_A", "u_B", "T_in_A", "T_in_B", "P_in_A", "P_in_B"):
            field = {"u": "u_mps", "T_in": "T_in_K", "P_in": "P_in_Pa"}[key[:-2]]
            _ensure(type(col["inlets"][key[-1]][field]) in (int, float))
        else:
            metric = col["metrics"][key]
            _ensure(metric["status"] == "available" and type(metric["value"]) in (int, float))
