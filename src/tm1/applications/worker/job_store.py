from collections import OrderedDict
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import os
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from tm1.applications.protocol import VERSION
from tm1.applications.protocol.catalog import validate_event_page
from tm1.applications.protocol.framing import ProtocolError
from tm1.file_io.output_lock import hold_lock, LockBusy
from tm1.file_io.text_file import read_json, write_text

TERMINAL = {'completed', 'failed', 'paused', 'cancelled', 'interrupted'}
TERMINAL_CACHE_SIZE = 32
SAMPLES = {'progress', 'iteration', 'outer_iteration', 'update'}

class TerminalUnreadable(OSError):
    """The child exited but another process still holds the terminal record."""

def bounded_event_data(value):
    if isinstance(value, str):
        return value[:4096]
    if isinstance(value, dict):
        return {key: bounded_event_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [bounded_event_data(item) for item in value]
    return value

def utc_now():
    return datetime.now(timezone.utc).isoformat()

def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True)

def terminal_digest(outcome):
    """Bind the child summary and outputs. Exclude parent lifecycle fields."""
    record = {k: outcome.get(k) for k in ('state', 'outputs', 'summary', 'error')}
    return hashlib.sha256(compact(record).encode('utf-8')).hexdigest()

def publish(path, value):
    write_text(path, compact(value) + '\n')

def failed(state, code, message, **details):
    return dict(state=state, outputs={}, summary={}, error=dict(code=code, message=message, details=details))

def supported_actions(route, args):
    if (route == 'optimization.export_ntop' and args.get('desktop_study') is True
            and args.get('ntop_action') in ('check', 'build')):
        return ['cancel']
    if route == 'study.helper' and args.get('phase_preview'):
        return ['cancel']
    if route in ('optimization.export_ntop', 'study.helper'):
        return []
    actions = ['cancel']
    if (route in ('run.resume', 'optimization.study', 'optimization.resume', 'optimization.repeat')
            or route == 'run.full' and args.get('checkpoint_interval_s') is not None):
        actions.append('pause')
    return actions

class Job:
    def __init__(self, directory, record, *, replay=False):
        self.directory = directory
        self.record = record
        self.job_id = record['job_id']
        self.log = []
        self.latest = {}
        self.revoked = False
        self.archive_required = False
        self.runtime = None
        self.returned_ns = self.ready_ns = None
        if 'compute_meta' in record:
            self.runtime = dict(job_id=self.job_id, attempt_no=record['attempt_no'],
                                mode=record['compute_meta']['mode'], cpu_limit=record['cpu_limit'],
                                stage='preparing')
        self.values = {key: record[key] for key in ('job_id', 'route', 'cpu_limit', 'created_utc')}
        self.values.update(state=None, started_utc=None, ended_utc=None, child_pid=None, exit_code=None,
                           supported_actions=supported_actions(record['route'], record['args']),
                           pause_requested=False, cancel_requested=False, outputs={}, summary={}, error=None)
        path = directory / 'events.jsonl'
        if path.exists():
            with path.open('rb' if replay else 'r+b') as stream:
                while True:
                    position = stream.tell()
                    line = stream.readline()
                    if not line:
                        break
                    if not line.endswith(b'\n'):
                        if replay:
                            raise ValueError('Incomplete terminal log')
                        stream.truncate(position)
                        stream.flush()
                        os.fsync(stream.fileno())
                        break
                    self.fold(json.loads(line))

    @property
    def state(self):
        return self.values['state']

    def fold(self, event):
        if event['seq'] != len(self.log) + 1 or event['job_id'] != self.job_id:
            raise ValueError('Invalid sequence or job ID in the lifecycle log')
        data = event['data']
        if event['type'] == 'state':
            self.values.update(data)
        elif event['type'] == 'control':
            action = data['action']
            if action == 'spawned':
                self.values['child_pid'] = data['child_pid']
            elif action == 'start_revoked':
                self.revoked = True
            elif action in ('pause_requested', 'cancel_requested'):
                self.values[action] = True
        self.log.append(event)

    def event(self, kind, data):
        if self.state in TERMINAL:
            return None
        event = dict(job_id=self.job_id, time_utc=utc_now(), type=kind, data=bounded_event_data(data))
        if kind in SAMPLES:
            event['after_seq'] = len(self.log)
            self.latest[kind] = event
        else:
            event['seq'] = len(self.log) + 1
            with (self.directory / 'events.jsonl').open('ab') as stream:
                stream.write((compact(event) + '\n').encode('utf-8'))
                stream.flush()
                os.fsync(stream.fileno())
            self.fold(event)
        return event

    def runtime_update(self, data):
        if self.runtime is None:
            return
        if 'returned_ns' in data:
            self.returned_ns = data['returned_ns']
        for key in ('stage', 'solve_ms', 'effective_threads', 'result_id'):
            if key in data:
                self.runtime[key] = data[key]

    def mark_ready(self, result_id, calibration_evidence=None):
        if calibration_evidence is not None:
            self.values['calibration_evidence'] = calibration_evidence
        if (self.runtime and self.state == 'completed' and self.returned_ns is not None
                and result_id and result_id == self.runtime.get('result_id') and self.ready_ns is None):
            self.ready_ns = monotonic_ns()
            self.runtime['postprocess_ms'] = (self.ready_ns - self.returned_ns) / 1e6

    def snapshot(self):
        reclaim = self.directory / 'reclaim.json'
        snap = dict(self.values, last_seq=len(self.log), latest=dict(self.latest),
                    reclaim=read_json(reclaim) if reclaim.exists() else None)
        if self.record['args'].get('adjoint_study'):
            update = self.latest.get('update', {}).get('data', {})
            if self.state in TERMINAL or snap['cancel_requested']:
                snap['supported_actions'] = []
            elif snap['pause_requested']:
                snap['supported_actions'] = ['cancel']
            else:
                snap['supported_actions'] = update.get('supported_actions', snap['supported_actions'])
        if self.runtime:
            runtime = dict(self.runtime)
            if self.state in TERMINAL:
                runtime['stage'] = 'failed' if self.state == 'interrupted' else self.state
            if self.state != 'completed':
                runtime.pop('result_id', None)
            if self.ready_ns is not None:
                runtime['ready_age_ms'] = (monotonic_ns() - self.ready_ns) / 1e6
            snap['runtime'] = runtime
        return snap

    def settle(self, exit_code=None):
        if self.state in TERMINAL:
            return None
        path = self.directory / 'terminal.json'
        if self.revoked:
            outcome = failed('failed', 'worker.child_start_timeout', 'The job child did not start in 30 s')
        else:
            try:
                outcome = read_json(path)
            except FileNotFoundError:
                if self.values['started_utc'] is not None:
                    state = 'interrupted' if self.record['args'].get('adjoint_study') else 'failed'
                    outcome = failed(state, 'worker.child_crashed', 'The job child ended without a terminal record')
                else:
                    outcome = failed('interrupted', 'worker.child_not_started', 'The job child did not start its route')
            except OSError as exc:
                raise TerminalUnreadable from exc
            if self.record['idempotency_key'].startswith('study-') and self.record['args'].get('desktop_study'):
                # The study adapter checks each output against its fixed layout.
                return self.event('state', dict(outcome, exit_code=exit_code, ended_utc=utc_now()))
            missing = next((role for role, value in outcome['outputs'].items() if not Path(value).exists()), None)
            if missing is not None:
                outcome = failed('failed', 'worker.output_missing', 'A published output is missing', role=missing)
        return self.event('state', dict(outcome, exit_code=exit_code, ended_utc=utc_now()))

class JobStore:
    def __init__(self, root, *, terminal_limit=TERMINAL_CACHE_SIZE):
        self.root = Path(root)
        self.terminal_limit = terminal_limit
        self.jobs = OrderedDict()
        self._index = None
        self.keys = {}
        self.recovering = set()
        self.pending_terminals = {}
        for path in self.root.glob('*/job.json'):
            job = Job(path.parent, read_json(path))
            self.register(job)
            if job.state is None:
                job.event('state', dict(state='submitted'))
            if job.revoked:
                job.settle()
                reclaim = job.directory / 'reclaim.json'
                if not reclaim.exists():
                    pid = job.values['child_pid']
                    reason = 'the worker that started the child ended before the child exit was confirmed'
                    publish(reclaim, dict(state='not_confirmed', child_pid=pid, reason=reason))
                    print(f'{job.job_id}: child {pid}: {reason}', flush=True)
            elif job.state not in TERMINAL:
                if job.state != 'lost':
                    job.event('state', dict(state='lost'))
                self.recovering.add(job.job_id)
            self.trim()

    def close(self):
        if self._index is not None:
            self._index.close()
            self._index = None

    def require_archive(self, job_id):
        """Disable live exports without loading an evicted job from disk."""
        job = self.jobs.get(job_id)
        if job is not None and job.state == 'completed':
            job.archive_required = True
        if self._index is not None:
            self._index.execute("UPDATE archived SET archive_required=1 WHERE id=? AND state='completed'", (job_id,))

    def require_archive_all(self):
        for job in self.jobs.values():
            if job.state == 'completed':
                job.archive_required = True
        if self._index is not None:
            self._index.execute("UPDATE archived SET archive_required=1 WHERE state='completed'")

    @staticmethod
    def _digest(job):
        return hashlib.sha256(compact([job.record, job.log]).encode()).digest()

    def trim(self):
        if len(self.jobs) <= self.terminal_limit:
            return
        terminal = [j for j in self.jobs.values() if j.state in TERMINAL]
        for job in terminal[:max(0, len(terminal) - self.terminal_limit)]:
            if self._index is None:
                # A private temporary index can spill to disk. The lifecycle files remain authoritative.
                self._index = sqlite3.connect('', isolation_level=None)
                self._index.execute('PRAGMA cache_size=-1024')
                self._index.execute('CREATE TABLE archived (id TEXT PRIMARY KEY, key TEXT UNIQUE, digest BLOB, '
                                    'extra TEXT, state TEXT, archive_required INTEGER)')
            key = job.record['idempotency_key']
            extra = compact([job.latest, job.runtime, job.returned_ns, job.ready_ns, job.values.get('calibration_evidence')])
            self._index.execute('INSERT OR REPLACE INTO archived VALUES (?, ?, ?, ?, ?, ?)',
                                (job.job_id, key, self._digest(job), extra, job.state, job.archive_required))
            del self.jobs[job.job_id]
            del self.keys[key]

    def find(self, job_id):
        if job := self.jobs.get(job_id):
            self.jobs.move_to_end(job_id)
            return job
        if self._index is None:
            return None
        row = self._index.execute('SELECT digest, extra, archive_required FROM archived WHERE id=?', (job_id,)).fetchone()
        if row is None:
            return None
        directory = self.root / job_id
        try:
            job = Job(directory, read_json(directory / 'job.json'), replay=True)
            if job.state not in TERMINAL or self._digest(job) != row[0]:
                raise ValueError('Invalid terminal job')
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise ProtocolError(-32000, 'job.not_found', 'Archived job changed', job_id=job_id) from exc
        job.latest, job.runtime, job.returned_ns, job.ready_ns, calibration = json.loads(row[1])
        if calibration is not None:
            job.values['calibration_evidence'] = calibration
        job.archive_required = bool(row[2])
        self.register(job)
        self.trim()
        return job

    def register(self, job):
        self.jobs[job.job_id] = job
        self.keys[job.record['idempotency_key']] = job

    def accept(self, key, route, args, cpu_limit, *, job_id=None, compute_meta=None, attempt_no=None):
        spec = dict(route=route, args=args, cpu_limit=cpu_limit)
        if compute_meta is not None:
            spec.update(compute_meta=compute_meta, attempt_no=attempt_no)
        self.trim()
        job = self.keys.get(key)
        if job is None and self._index is not None:
            prior = self._index.execute('SELECT id FROM archived WHERE key=?', (key,)).fetchone()
            if prior:
                job = self.get(prior[0])
        if job is not None:
            original = {k: job.record[k] for k in spec}
            if compact(spec) != compact(original):
                raise ProtocolError(-32000, 'job.idempotency_conflict', 'The submit key has different arguments')
            return job, False
        job_id = str(uuid4()) if job_id is None else str(job_id)
        directory = self.root / job_id
        directory.mkdir()
        record = dict(format='tm1_job_v1', protocol=VERSION, job_id=job_id, idempotency_key=key,
                      created_utc=utc_now(), **spec)
        publish(directory / 'job.json', record)
        job = Job(directory, record)
        self.register(job)
        job.event('state', dict(state='submitted'))
        return job, True

    def get(self, job_id):
        job = self.find(job_id)
        if job is None:
            raise ProtocolError(-32000, 'job.not_found', 'Job not found', job_id=job_id)
        return job

    def settle(self, job, exit_code=None):
        try:
            event = job.settle(exit_code)
        except TerminalUnreadable:
            # Only live children must delay shutdown. Keep the exit code for the next read.
            self.pending_terminals[job.job_id] = exit_code
            return job.event('state', dict(state='lost')) if job.state != 'lost' else None
        self.pending_terminals.pop(job.job_id, None)
        return event

    def recover(self):
        for job_id, code in tuple(self.pending_terminals.items()):
            event = self.settle(self.jobs[job_id], code)
            if event is not None:
                yield event
        for job_id in tuple(self.recovering):
            job = self.jobs[job_id]
            with ExitStack() as stack:
                try:
                    stack.enter_context(hold_lock(job.directory / 'child.lock'))
                except LockBusy:
                    continue
                event = self.settle(job)
            self.recovering.remove(job_id)
            if event is not None:
                yield event

def status(service, job_id):
    return service.store.get(job_id).snapshot()

def events(service, job_id, after_seq, until_seq, limit):
    validate_event_page(after_seq, until_seq, limit)
    job = service.store.get(job_id)
    stop = min(until_seq, len(job.log))
    page, size = [], 2
    for index in range(after_seq, min(after_seq + limit, stop)):
        event = job.log[index]
        cost = len(compact(event).encode('utf-8')) + bool(page)
        if size + cost > 8 * 1024 * 1024:
            break
        size += cost
        page.append(event)
    return dict(events=page, has_more=after_seq + len(page) < stop)
