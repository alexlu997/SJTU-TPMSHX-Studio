from copy import deepcopy
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.history_store import _resolve_root_final_path
from tm1.applications.worker.study_report_facts import seal
from tm1.applications.worker.thread_index import _compact, _scan, list_threads, open_thread


def _record(ident, seq=1, previous='0'*64, kind='created'):
    def encode(obj):
        return json.dumps(obj, separators=(',', ':')).encode()

    event = dict(schema_version=1, thread_id=ident, seq=seq, utc_ms=123, kind=kind, prev_hash=previous)
    digest = hashlib.sha256(encode(event)).hexdigest()
    return encode(dict(event=event, hash=digest)) + b'\n', digest


def _fixture(root):
    folder = root/'v1'/'threads'/str(uuid4())
    folder.mkdir(parents=True)
    line, digest = _record(folder.name)
    path = folder/'thread.jsonl'
    path.write_bytes(line)
    return path, line, digest


def _list(root):
    return list_threads(root, _resolve_root_final_path(root))


def _open(root, ident, expected=None):
    history = SimpleNamespace(root=root, _root_final_path=_resolve_root_final_path(root))
    return open_thread(SimpleNamespace(history=history), id=ident, expected_hash=expected)


@pytest.mark.parametrize("name", ["legacy", "mixed"])
def test_harness_frozen_index_rebuild_does_not_rewrite(tmp_path, name):
    source = Path(__file__).resolve().parents[3] / "desktop/tests/fixtures/harness_v2" / (name + ".jsonl")
    data = source.read_bytes()
    ident = json.loads(data.splitlines()[0])["event"]["thread_id"]
    path = tmp_path / "v1/threads" / ident / "thread.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    stamp = path.stat().st_mtime_ns
    for _ in range(2):
        row, = _list(tmp_path)["items"]
        assert row["health"] == "ok" and _open(tmp_path, ident, row["hash"]) == row
        assert path.read_bytes() == data and path.stat().st_mtime_ns == stamp


def _study_journal(ident, entries):
    buf, previous = _record(ident)
    for seq, (kind, payload) in enumerate(entries, 2):
        event = dict(schema_version=5 if kind.startswith("study_") or kind == "compaction_v2" else 1,
                     thread_id=ident, seq=seq, utc_ms=124, kind=kind, prev_hash=previous,
                     payload=_compact(payload).decode())
        previous = hashlib.sha256(_compact(event)).hexdigest()
        buf += _compact(dict(event=event, hash=previous)) + b"\n"
    return buf


def check_adjoint_replay(root, text, p, req, hit, columns):
    """Replay an actual Worker receipt and reject mutations with fresh outer hashes."""
    ident = p["thread_id"]
    approval = dict(proposal_seq=3, automatic=False, request_id=req["request_id"],
                    study_proposal_hash=p["study_proposal_hash"], task_sha256=p["task_sha256"])
    binding = dict(format="StudyBinding/v1", approval_seq=4, job_id=hit["job"]["job_id"],
                   request_id=req["request_id"], kind="adjoint", study_id=hit["study_id"], attempt_id=hit["attempt_id"],
                   study_proposal_hash=p["study_proposal_hash"], task_sha256=p["task_sha256"])
    facts = dict(format="StudyFactSet/v1", thread_id=ident, seq=6, origin="binding", columns=[columns[1]], comparison=None)
    facts["id"] = seal(facts)
    link = dict(seq=6, fact_set_id=facts["id"], column=0, metric="Q_adv_A")
    events = [("user", dict(text=text, references=[])), ("study_proposal", p), ("study_approved", approval),
              ("study_binding", binding), ("study_evidence", facts), ("assistant", dict(segments=[dict(reference=link)]))]
    path = root / "v1/threads" / ident / "thread.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _study_journal(ident, events)
    path.write_bytes(data)
    assert _open(root, ident)["seq"] == 7
    assert _list(root)["items"][0]["health"] == "ok"
    assert path.read_bytes() == data

    def deny(entries):
        with pytest.raises(ValueError):
            _scan(BytesIO(_study_journal(ident, entries)), ident)

    deny(events[:2] + [events[3]])
    deny(events[:3] + [events[2]])
    deny(events[:4] + [events[3]])
    deny(events[:2] + [("study_approved", dict(approval, automatic=True))])
    deny(events[:3] + [("study_binding", dict(binding, kind="continuous"))])
    deny(events[:3] + [("study_binding", dict(binding, request_id=str(uuid4())))])
    deny(events[:3] + [("study_binding", dict(binding, attempt_id=str(uuid4()))), events[4]])
    for key, value in (("kind", "continuous"), ("base_sha256", "1"*64),
                       ("cost", dict(p["cost"], evaluations=1)), ("source_refs", []),
                       ("grounding", [dict(field="n_init")])):
        bad = dict(p, **{key: value})
        bad.pop("study_proposal_hash")
        bad["study_proposal_hash"] = seal(bad)
        deny([events[0], ("study_proposal", bad)])
    for field in ("source_step", "max_replay_defect", "linear_residual", "Q_adv_A_W", "trace"):
        deny(events[:5] + [("assistant", dict(segments=[dict(reference=dict(link, metric=field))]))])
    for route, value in (
        ("adjoint.role", "baseline"), ("adjoint.source", "geometry_surrogate_v1"), ("adjoint.source_step", 1),
        ("reference.pick.key.index", 2), ("adjoint.states.design", "eligible"), ("adjoint.states.handoff", "ready"),
        ("adjoint.task_sha256", "2"*64), ("adjoint.comparison.relative.dP_B", 1.0),
        ("adjoint.comparison.inlet_mass_change_kg_s.A", 1.0), ("adjoint.trace.result_id", str(uuid4())),
        ("adjoint.trace.controls_mm", [1.0]*100), ("metrics.Q_adv_A.value", 12.0), ("metrics.Q.value", 12.0),
        ("metrics.linear_residual", dict(status="available", unit="1", value=0.0)),
    ):
        forged = deepcopy(facts)
        node = forged["columns"][0]
        *keys, field = route.split(".")
        for k in keys:
            node = node[k]
        node[field] = value
        forged.pop("id")
        forged["id"] = seal(forged)
        deny(events[:4] + [("study_evidence", forged)])


def test_open_verifies_only_the_target(tmp_path, monkeypatch):
    path, first, digest = _fixture(tmp_path)
    _fixture(tmp_path)
    ident = path.parent.name
    expected = next(r for r in _list(tmp_path)['items'] if r['id'] == ident)

    def unexpected(*args):
        pytest.fail('A targeted open must not read the index or enumerate threads.')

    original = Path.open

    def checked_open(file, *args, **kwargs):
        assert file == path
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, 'iterdir', unexpected)
    monkeypatch.setattr(Path, 'open', checked_open)
    assert _open(tmp_path, ident) == _open(tmp_path, ident, digest) == expected
    for bad_id, bad_hash in [('../' + ident, None), (ident, 'bad'), (ident, '0'*64)]:
        with pytest.raises(ProtocolError):
            _open(tmp_path, bad_id, bad_hash)
    second, _ = _record(ident, 2, digest, 'hidden')
    path.write_bytes(first + second)
    assert _open(tmp_path, ident)['hidden']
    with pytest.raises(ProtocolError) as stale:
        _open(tmp_path, ident, digest)
    assert stale.value.data['code'] == 'thread.stale'
    path.write_bytes(first.replace(b'123', b'124'))
    with pytest.raises(ProtocolError) as corrupt:
        _open(tmp_path, ident)
    assert corrupt.value.data['code'] == 'thread.corrupt'


def test_projection(tmp_path):
    path, first, digest = _fixture(tmp_path)
    root = tmp_path/'v1'
    history = root/'history.sqlite3'
    history.write_bytes(b'untouched')
    db = root/'threads.sqlite3'
    assert _list(tmp_path)['rebuilt']
    assert not _list(tmp_path)['rebuilt']
    second, hash2 = _record(path.parent.name, 2, digest, 'hidden')
    path.write_bytes(first+second)
    hidden, = _list(tmp_path)['items']
    assert hidden['hidden'] and hidden['seq'] == 2 and hidden['hash'] == hash2
    for damage in (b'bad index', b''):
        db.write_bytes(damage)
        assert _list(tmp_path)['items'] == [hidden]
        assert damage in [p.read_bytes() for p in root.glob('threads-corrupt-*.sqlite3')]
    db.rename(root/'saved.db')
    assert _list(tmp_path)['items'] == [hidden]
    third, _ = _record(path.parent.name, 3, hash2, 'restored')
    path.write_bytes(first+second+third)
    assert not _list(tmp_path)['items'][0]['hidden']
    assert history.read_bytes() == b'untouched'
    assert not (root/'runs').exists()


@pytest.mark.parametrize('fault,health', [
    (lambda data: data[:-1], 'truncated'), (lambda data: data+data, 'corrupt'),
    (lambda data: data.replace(b'"seq":1', b'"seq":3'), 'corrupt'),
    (lambda data: data.replace(b'_version":1', b'_version":2'), 'newer'),
    (lambda data: data.replace(b'created', b'hidden'), 'corrupt'),
    (lambda data: data.replace(b'"seq":1', b'"seq":1,"seq":1'), 'corrupt'),
])
def test_fault(tmp_path, fault, health):
    path, first, _ = _fixture(tmp_path)
    _fixture(tmp_path)
    path.write_bytes(fault(first))
    assert sorted(r['health'] for r in _list(tmp_path)['items']) == sorted(('ok', health))
    with pytest.raises(ProtocolError) as error:
        _open(tmp_path, path.parent.name)
    assert error.value.data['code'] == 'thread.' + health
    assert path.read_bytes() == fault(first)


def test_links(tmp_path):
    path, _, _ = _fixture(tmp_path)
    outside = tmp_path/'keep'
    outside.hardlink_to(path)
    assert _list(tmp_path)['items'][0]['health'] == 'unavailable'
    with pytest.raises(ProtocolError) as error:
        _open(tmp_path, path.parent.name)
    assert error.value.data['code'] == 'thread.unavailable'
    db = tmp_path/'v1/threads.sqlite3'
    Path(tmp_path/'shared').hardlink_to(db)
    with pytest.raises(ProtocolError):
        _list(tmp_path)


def test_newer_index(tmp_path):
    (tmp_path/'v1').mkdir()
    _list(tmp_path)
    database = tmp_path/'v1/threads.sqlite3'
    conn = sqlite3.connect(database)
    conn.execute('PRAGMA user_version=2')
    conn.close()
    before = database.read_bytes()
    with pytest.raises(ProtocolError, match='更高版本'):
        _list(tmp_path)
    assert database.read_bytes() == before


def test_local_comparison_is_not_blank(tmp_path):
    path, data, digest = _fixture(tmp_path)
    event = dict(schema_version=2, thread_id=path.parent.name, seq=2, utc_ms=124, kind='evidence',
                 prev_hash=digest, payload=json.dumps({'format': 'FactSet/v1', 'origin': 'local'}))
    encoded = json.dumps(event, separators=(',', ':')).encode()
    record = dict(event=event, hash=hashlib.sha256(encoded).hexdigest())
    path.write_bytes(data + json.dumps(record, separators=(',', ':')).encode() + b'\n')
    item, = _list(tmp_path)['items']
    assert item['status'] == 'active' and item['title'] == '工况对比'


def test_title_and_event_hash(tmp_path):
    path, data, digest = _fixture(tmp_path)
    valid_compaction = {
        'format': 'Compaction/v1',
        'first_kept_seq': 8,
        'evidence_seqs': [7],
        'summary': '已归档早期工况分析',
        'tokens_before': 36000,
        'trigger': 'auto',
        'mode': 'llm_summary',
    }
    for i, (kind, payload) in enumerate([('user', {'text': '测试'}), ('title', {'text': '上海双流体'}),
                                         ('proposal', {'u': .00000000004}), ('approved', {}), ('binding', {}),
                                         ('evidence', {'format': 'FactSet/v1'}),
                                         ('figure', {'format': 'Figure/v1'}),
                                         ('compaction', valid_compaction)], 2):
        version = 3 if kind == 'compaction' else 2 if kind in ('evidence', 'figure') else 1
        event = dict(schema_version=version, thread_id=path.parent.name, seq=i, utc_ms=124, kind=kind,
                     prev_hash=digest, payload=json.dumps(payload, ensure_ascii=False))

        def encode(obj):
            return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()

        digest = hashlib.sha256(encode(event)).hexdigest()
        data += encode(dict(event=event, hash=digest)) + b'\n'
    path.write_bytes(data)
    row, = _list(tmp_path)['items']
    assert row['title'] == '上海双流体' and row['seq'] == 9 and row['status'] == 'active'
    path.write_bytes(data.replace(b'approved', b'proposal'))
    bad, = _list(tmp_path)['items']
    assert bad['health'] == 'corrupt' and bad['title'] != row['title']


def test_compaction_schema_version_guards(tmp_path):
    path, data, digest = _fixture(tmp_path)

    def encode(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()

    base_payload = {
        'format': 'Compaction/v1',
        'first_kept_seq': 2,
        'evidence_seqs': [],
        'summary': 'ok',
        'tokens_before': 100,
        'trigger': 'manual',
        'mode': 'llm_summary',
    }
    for version, expected in [(1, 'corrupt'), (2, 'corrupt'), (4, 'newer')]:
        event = dict(schema_version=version, thread_id=path.parent.name, seq=2, utc_ms=124, kind='compaction',
                     prev_hash=digest, payload=json.dumps(base_payload, ensure_ascii=False))
        line = encode(dict(event=event, hash=hashlib.sha256(encode(event)).hexdigest())) + b'\n'
        path.write_bytes(data + line)
        row, = _list(tmp_path)['items']
        assert row['health'] == expected


@pytest.mark.parametrize('bad_payload', [
    {'format': 'Compaction/v1', 'first_kept_seq': 4},  # missing fields
    {'format': 'Compaction/v1', 'first_kept_seq': 2, 'evidence_seqs': [], 'summary': 'ok',
     'tokens_before': 100, 'trigger': 'manual', 'mode': 'llm_summary'},  # regresses before previous kept=4
    {'format': 'Compaction/v1', 'first_kept_seq': 99, 'evidence_seqs': [3], 'summary': 'ok',
     'tokens_before': 100, 'trigger': 'manual', 'mode': 'llm_summary'},  # first_kept_seq > current seq
    {'format': 'Compaction/v1', 'first_kept_seq': 5, 'evidence_seqs': [2], 'summary': 'ok',
     'tokens_before': 100, 'trigger': 'manual', 'mode': 'llm_summary'},  # seq 2 is user, not evidence
    {'format': 'Compaction/v1', 'first_kept_seq': 5, 'evidence_seqs': [3, 3], 'summary': 'ok',
     'tokens_before': 100, 'trigger': 'manual', 'mode': 'llm_summary'},  # duplicate evidence seq
    {'format': 'Compaction/v1', 'first_kept_seq': 5, 'evidence_seqs': [3], 'summary': 'leak sk-secret',
     'tokens_before': 100, 'trigger': 'manual', 'mode': 'llm_summary'},  # unsafe summary token
    {'format': 'Compaction/v1', 'first_kept_seq': 5, 'evidence_seqs': [3], 'summary': 'a' * 16385,
     'tokens_before': 100, 'trigger': 'manual', 'mode': 'llm_summary'},  # summary > 16 KiB
])
def test_compaction_invalid_payloads_match_rust(tmp_path, bad_payload):
    path, data, digest = _fixture(tmp_path)

    def encode(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()

    # Build seq 2 (user), seq 3 (evidence), seq 4 (valid compaction with first_kept_seq=4).
    seed = [
        (1, 'user', {'text': '问'}),
        (2, 'evidence', {'format': 'FactSet/v1'}),
        (3, 'compaction', {
            'format': 'Compaction/v1', 'first_kept_seq': 4, 'evidence_seqs': [3],
            'summary': '第一次归档', 'tokens_before': 500, 'trigger': 'auto', 'mode': 'llm_summary',
        }),
    ]
    for seq_no, (ver, kind, payload) in enumerate(seed, 2):
        ev = dict(schema_version=ver, thread_id=path.parent.name, seq=seq_no, utc_ms=124, kind=kind,
                  prev_hash=digest, payload=json.dumps(payload, ensure_ascii=False))
        digest = hashlib.sha256(encode(ev)).hexdigest()
        data += encode(dict(event=ev, hash=digest)) + b'\n'
    bad_ev = dict(schema_version=3, thread_id=path.parent.name, seq=5, utc_ms=125, kind='compaction',
                  prev_hash=digest, payload=json.dumps(bad_payload, ensure_ascii=False))
    bad_line = encode(dict(event=bad_ev, hash=hashlib.sha256(encode(bad_ev)).hexdigest())) + b'\n'
    path.write_bytes(data + bad_line)
    row, = _list(tmp_path)['items']
    assert row['health'] == 'corrupt'


def _sweep_proposed(sweep_id, sweep_hash):
    return {
        'format': 'Sweep/v1',
        'phase': 'proposed',
        'sweep_id': sweep_id,
        'sweep_hash': sweep_hash,
        'base_kind': 'preset',
        'base_label': '上海 2D',
        'base_preset': 'shanghai-2d',
        'base_run': None,
        'base_changes': [],
        'auto_grid': True,
        'parameter': 'a_velocity',
        'parameter_label': 'A 入口速度',
        'mode': 'values',
        'points': [
            {'index': 0, 'label': '15 m/s', 'proposal_hash': '1' * 64,
             'actual_shape': [132, 31], 'cell_count': 4092, 'warning_count': 0, 'warnings': []},
            {'index': 1, 'label': '25 m/s', 'proposal_hash': '2' * 64,
             'actual_shape': [132, 31], 'cell_count': 4092, 'warning_count': 0, 'warnings': []},
        ],
        'total_cells': 8184,
    }


def test_sweep_v4_valid_and_version_guards(tmp_path):
    path, data, digest = _fixture(tmp_path)
    sid = str(uuid4())
    shash = 'a' * 64

    def encode(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()

    proposed = _sweep_proposed(sid, shash)
    approved = {
        'format': 'Sweep/v1',
        'phase': 'approved',
        'sweep_id': sid,
        'sweep_hash': shash,
        'selected_indices': [0, 1],
        'failure_policy': 'stop_on_error',
        'point_requests': [str(uuid4()), str(uuid4())],
    }
    buf = data
    prev = digest
    for seq_no, payload in [(2, proposed), (3, approved)]:
        ev = dict(schema_version=4, thread_id=path.parent.name, seq=seq_no, utc_ms=125, kind='sweep',
                  prev_hash=prev, payload=json.dumps(payload, ensure_ascii=False))
        prev = hashlib.sha256(encode(ev)).hexdigest()
        buf += encode(dict(event=ev, hash=prev)) + b'\n'
    path.write_bytes(buf)
    row, = _list(tmp_path)['items']
    assert row['health'] == 'ok' and row['seq'] == 3

    # Wrong versions: 3 -> corrupt, 5 -> newer.
    for ver, expected in [(3, 'corrupt'), (5, 'newer')]:
        ev = dict(schema_version=ver, thread_id=path.parent.name, seq=2, utc_ms=125, kind='sweep',
                  prev_hash=digest, payload=json.dumps(proposed, ensure_ascii=False))
        line = encode(dict(event=ev, hash=hashlib.sha256(encode(ev)).hexdigest())) + b'\n'
        path.write_bytes(data + line)
        row, = _list(tmp_path)['items']
        assert row['health'] == expected


@pytest.mark.parametrize('bad_kind', [
    'approved_without_proposed',
    'duplicate_approved',
    'hash_mismatch',
    'single_point_only',
    'out_of_order_indices',
    'bad_policy',
    'missing_actual_shape',
    'out_of_order_point_index',
    'duplicate_point_requests',
    'cross_sweep_reused_request',
    'contradictory_preset_base',
    'base_run_extra_field',
    'unsafe_point_label',
    'unsafe_nbsp_bearer',
    'unsafe_kelvin_sk',
    'utf8_label_over_32_bytes',
    'shape_product_mismatch',
    'over_max_safe_int',
    'point_approved_wrong_slot_hash',
    'point_approved_automatic_true',
    'point_approved_duplicate_slot',
    'binding_before_point_approval',
    'binding_duplicate_request',
    'binding_duplicate_job',
    'binding_wrong_number',
    'binding_cross_thread',
    'binding_duplicate_evidence',
])
def test_sweep_invalid_payloads_rejected(tmp_path, bad_kind):
    path, data, digest = _fixture(tmp_path)
    sid = str(uuid4())
    shash = 'b' * 64

    def encode(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()

    def append_ev(buf, prev, seq_no, payload, kind='sweep', ver=4):
        ev = dict(schema_version=ver, thread_id=path.parent.name, seq=seq_no, utc_ms=125, kind=kind,
                  prev_hash=prev, payload=json.dumps(payload, ensure_ascii=False))
        h = hashlib.sha256(encode(ev)).hexdigest()
        return buf + encode(dict(event=ev, hash=h)) + b'\n', h

    proposed = _sweep_proposed(sid, shash)
    approved = {
        'format': 'Sweep/v1', 'phase': 'approved', 'sweep_id': sid, 'sweep_hash': shash,
        'selected_indices': [0, 1], 'failure_policy': 'stop_on_error',
        'point_requests': [str(uuid4()), str(uuid4())],
    }
    if bad_kind == 'approved_without_proposed':
        buf, _ = append_ev(data, digest, 2, approved)
    elif bad_kind == 'duplicate_approved':
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, prev = append_ev(buf, prev, 3, approved)
        buf, _ = append_ev(buf, prev, 4, approved)
    elif bad_kind == 'hash_mismatch':
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, _ = append_ev(buf, prev, 3, {**approved, 'sweep_hash': 'c' * 64})
    elif bad_kind == 'single_point_only':
        bad_prop = {**proposed, 'points': proposed['points'][:1]}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'out_of_order_indices':
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, _ = append_ev(buf, prev, 3, {**approved, 'selected_indices': [1, 0]})
    elif bad_kind == 'missing_actual_shape':
        pt0 = {k: v for k, v in proposed['points'][0].items() if k != 'actual_shape'}
        bad_prop = {**proposed, 'points': [pt0, proposed['points'][1]]}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'out_of_order_point_index':
        pt0 = {**proposed['points'][0], 'index': 1}
        pt1 = {**proposed['points'][1], 'index': 0}
        bad_prop = {**proposed, 'points': [pt0, pt1]}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'duplicate_point_requests':
        dup = str(uuid4())
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, _ = append_ev(buf, prev, 3, {**approved, 'point_requests': [dup, dup]})
    elif bad_kind == 'cross_sweep_reused_request':
        sid2 = str(uuid4())
        shash2 = 'd' * 64
        proposed2 = _sweep_proposed(sid2, shash2)
        approved2 = {
            'format': 'Sweep/v1', 'phase': 'approved', 'sweep_id': sid2, 'sweep_hash': shash2,
            'selected_indices': [0, 1], 'failure_policy': 'stop_on_error',
            'point_requests': [approved['point_requests'][0], str(uuid4())],
        }
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, prev = append_ev(buf, prev, 3, approved)
        buf, prev = append_ev(buf, prev, 4, proposed2)
        buf, _ = append_ev(buf, prev, 5, approved2)
    elif bad_kind == 'contradictory_preset_base':
        bad_prop = {**proposed, 'auto_grid': False}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'base_run_extra_field':
        bad_prop = {
            **proposed,
            'base_kind': 'run',
            'base_preset': None,
            'auto_grid': False,
            'base_run': {
                'number': 1, 'job_id': str(uuid4()), 'row_version': 1,
                'expected_result_id': None, 'expected_sha256': None, 'extra': 'bad',
            },
        }
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'unsafe_point_label':
        pt0 = {**proposed['points'][0], 'label': 'sk-secret-value'}
        bad_prop = {**proposed, 'points': [pt0, proposed['points'][1]]}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'unsafe_nbsp_bearer':
        pt0 = {**proposed['points'][0], 'label': 'Bearer\u00a0secret'}
        bad_prop = {**proposed, 'points': [pt0, proposed['points'][1]]}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'unsafe_kelvin_sk':
        pt0 = {**proposed['points'][0], 'label': 's\u212a-secret'}
        bad_prop = {**proposed, 'points': [pt0, proposed['points'][1]]}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'utf8_label_over_32_bytes':
        bad_prop = {**proposed, 'parameter_label': '温' * 11}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'shape_product_mismatch':
        pt0 = {**proposed['points'][0], 'cell_count': 4093}
        bad_prop = {**proposed, 'points': [pt0, proposed['points'][1]], 'total_cells': 8185}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'over_max_safe_int':
        big = 1 << 53
        pt0 = {**proposed['points'][0], 'actual_shape': [big, 1], 'cell_count': big}
        bad_prop = {**proposed, 'points': [pt0, proposed['points'][1]], 'total_cells': big + 4092}
        buf, _ = append_ev(data, digest, 2, bad_prop)
    elif bad_kind == 'point_approved_wrong_slot_hash':
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, prev = append_ev(buf, prev, 3, approved)
        buf, _ = append_ev(
            buf, prev, 4,
            {'proposal_hash': '2' * 64, 'request_id': approved['point_requests'][0], 'automatic': False},
            kind='approved', ver=1,
        )
    elif bad_kind == 'point_approved_automatic_true':
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, prev = append_ev(buf, prev, 3, approved)
        buf, _ = append_ev(
            buf, prev, 4,
            {'proposal_hash': '1' * 64, 'request_id': approved['point_requests'][0], 'automatic': True},
            kind='approved', ver=1,
        )
    elif bad_kind.startswith('binding_'):
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, prev = append_ev(buf, prev, 3, approved)
        req0, req1 = approved['point_requests']
        job = str(uuid4())
        binding = dict(request_id=req0, job_id=job, number=9)
        if bad_kind == 'binding_before_point_approval':
            buf, _ = append_ev(buf, prev, 4, binding, 'binding', 1)
        else:
            point = dict(proposal_hash='1'*64, request_id=req0, automatic=False)
            buf, prev = append_ev(buf, prev, 4, point, 'approved', 1)
            buf, prev = append_ev(buf, prev, 5, binding, 'binding', 1)
            if bad_kind == 'binding_duplicate_request':
                buf, _ = append_ev(buf, prev, 6, dict(binding, job_id=str(uuid4())), 'binding', 1)
            elif bad_kind == 'binding_duplicate_job':
                second = dict(proposal_hash='2'*64, request_id=req1, automatic=False)
                buf, prev = append_ev(buf, prev, 6, second, 'approved', 1)
                buf, _ = append_ev(buf, prev, 7, dict(binding, request_id=req1), 'binding', 1)
            else:
                sample = dict(job_id=job, number=10 if bad_kind == 'binding_wrong_number' else 9)
                thread = str(uuid4()) if bad_kind == 'binding_cross_thread' else path.parent.name
                facts = dict(origin='binding', thread_id=thread, seq=6, runs=[sample], format='FactSet/v1', id='a'*64)
                buf, prev = append_ev(buf, prev, 6, facts, 'evidence', 2)
                if bad_kind == 'binding_duplicate_evidence':
                    buf, _ = append_ev(buf, prev, 7, dict(facts, seq=7), 'evidence', 2)
    elif bad_kind == 'point_approved_duplicate_slot':
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, prev = append_ev(buf, prev, 3, approved)
        pt_app = {'proposal_hash': '1' * 64, 'request_id': approved['point_requests'][0], 'automatic': False}
        buf, prev = append_ev(buf, prev, 4, pt_app, kind='approved', ver=1)
        buf, _ = append_ev(buf, prev, 5, pt_app, kind='approved', ver=1)
    else:
        buf, prev = append_ev(data, digest, 2, proposed)
        buf, _ = append_ev(buf, prev, 3, {**approved, 'failure_policy': 'ignore'})
    path.write_bytes(buf)
    row, = _list(tmp_path)['items']
    assert row['health'] == 'corrupt'
