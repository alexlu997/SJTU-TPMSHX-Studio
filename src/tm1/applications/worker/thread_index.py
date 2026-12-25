"""Project local report events into a disposable, independent SQLite index."""
from contextlib import closing, ExitStack
import hashlib
import json
import os
import sqlite3
from uuid import uuid4

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.history_store import (
    _ensure_local_subtree, _pin_members, _UUID_RE,
)

_FIELDS = ('schema_version', 'thread_id', 'seq', 'utc_ms', 'kind', 'prev_hash')
_COLUMNS = ('id', 'title', 'utc_ms', 'status', 'hidden', 'seq', 'health', 'hash')
_SCHEMA = ('CREATE TABLE threads(id TEXT PRIMARY KEY,title TEXT,utc_ms INTEGER,status TEXT,'
           'hidden INTEGER,seq INTEGER,health TEXT,hash TEXT)')
_LIMIT = 16 * 1024 * 1024
_COMPACTION_KEYS = frozenset(('format', 'first_kept_seq', 'evidence_seqs', 'summary',
                              'tokens_before', 'trigger', 'mode'))
_UNSAFE_TOKENS = ('sk-', 'bearer ', 'basic ', 'api_key', 'api-key', 'apikey', 'authorization:',
                  'reasoning_content', 'file:', '\\', ':/', '../', '/users/', '/home/',
                  '/tmp/', '/mnt/', '/var/', '/etc/', '/proc/', '/v1/runs/')


def _safe_text(text):
    if any((ord(c) < 32 or 127 <= ord(c) <= 159) and c not in '\t\n\r' for c in text):
        return False
    normalized = ' '.join(text.lower().split())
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
        known_version = (3 if kind == 'compaction'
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
                                                 'binding', 'compaction', 'error', 'cancelled', 'title', 'evidence',
                                                 'figure'):
                raise ValueError
            payload = json.loads(event['payload'], object_pairs_hook=_payload_fields)
            _compact(payload)
            if not isinstance(payload, dict):
                raise ValueError
            if kind == 'evidence':
                evidence_seqs.add(seq + 1)
                if not title and payload.get('origin') == 'local':
                    title = '工况对比'
            elif kind == 'compaction':
                prev_kept = _check_compaction(payload, seq + 1, prev_kept, evidence_seqs)
            elif kind == 'title':
                title = payload['text']
                if type(title) is not str or not 0 < len(title) <= 36 or any(
                        ord(c) < 32 or 127 <= ord(c) <= 159 for c in title):
                    raise ValueError
        expected_version = 3 if kind == 'compaction' else 2 if kind in ('evidence', 'figure') else 1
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
        return {'items': [dict(zip(_COLUMNS, row, strict=True), hidden=bool(row[4])) for row in rows],
                'rebuilt': rebuilt}
