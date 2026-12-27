"""Project local report events into a disposable, independent SQLite index."""
from contextlib import closing, ExitStack
import hashlib
import json
import os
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
        if rid is not None and (type(rid) is not str or not rid.strip()):
            raise ValueError
        if s['measured_match']:
            if not has_index or overall['status'] != 'measured' or s['reasons'] or not rid:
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
        record = json.loads(line)
        event = record['event']
        version = event['schema_version']
        kind = event['kind']
        known_version = (4 if kind == 'sweep'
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
            if not seq or hidden or kind not in ('user', 'assistant', 'proposal', 'approved', 'tool',
                                                 'binding', 'compaction', 'sweep', 'error', 'cancelled',
                                                 'title', 'evidence', 'figure'):
                raise ValueError
            payload = json.loads(event['payload'], object_pairs_hook=_payload_fields)
            _compact(payload)
            if not isinstance(payload, dict):
                raise ValueError
            if kind == 'evidence':
                for source in payload.get('runs', ()):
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
                if job in sweep_jobs:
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
        expected_version = (4 if kind == 'sweep'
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
    """Run under worker.lock. The Rust actor serializes journal changes."""
    v1 = root/'v1'
    logs = v1/'threads'
    index = v1/'threads.sqlite3'
    with ExitStack() as pins:
        _pin_members(pins, root, final, v1, ())
        logs.mkdir(exist_ok=True)
        _ensure_local_subtree(root, logs)
        _pin_members(pins, root, final, logs, ())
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
