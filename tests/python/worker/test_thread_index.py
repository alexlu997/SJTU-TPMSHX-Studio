import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.history_store import _resolve_root_final_path
from tm1.applications.worker.thread_index import list_threads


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
    assert path.read_bytes() == fault(first)


def test_links(tmp_path):
    path, _, _ = _fixture(tmp_path)
    outside = tmp_path/'keep'
    outside.hardlink_to(path)
    assert _list(tmp_path)['items'][0]['health'] == 'unavailable'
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
