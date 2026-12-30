from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace
import os
from pathlib import Path
from queue import Empty, Full, Queue
import signal
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic
import traceback

from tm1._version import __version__
from tm1.applications.protocol import VERSION
from tm1.applications.protocol.catalog import Catalog
from tm1.applications.protocol.envelope import FROM_CHILD, private_notifications, request
from tm1.applications.protocol.framing import ProtocolError, decode_json, encode, error_reply, read_frames

def hello(catalog, args, client, protocols, *, exchange=None, build_fingerprint=None):
    from tm1.cpp_interface import extensions
    from tm1.run_control.module_ports import RunControl, resolve_control

    solver_path = resolve_control(RunControl(native_library=args.native_library,
                                             native_table_directory=args.native_table_directory)).native_library
    def extension(name, path=None):
        loaded = extensions.load(name, path)
        return dict(name=name, abi_version=loaded.module.INTERFACE_VERSION,
                    source_commit=(loaded.published or {}).get('source_commit'))

    solver = extension('solver', solver_path)
    preparation = extension('preparation')
    libraries = [extension('geometry'), solver, preparation, extension('result')]
    payload = dict(protocol=VERSION, package_version=__version__, operations=catalog.operations,
                   routes=catalog.routes, native_libraries=libraries,
                   field_exchange_session=exchange.session_token if exchange is not None else None)
    if getattr(args, 'desktop_physics', None) == 'hx-v1':
        payload.update(desktop_physics='hx-v1', phase_v2=True)
    if build_fingerprint is not None:
        payload['build_fingerprint'] = build_fingerprint
    return payload

def _read(reader, catalog, events):
    status, final_frame = 1, None
    try:
        with reader:
            frames = read_frames
            if 'study.caps' in catalog.operations:
                from .study_protocol import desktop_frames
                frames = desktop_frames
            for message in frames(reader):
                identifier, method, params = request(message)
                try:
                    if method not in catalog.operations and method != 'sys.shutdown':
                        raise ProtocolError(-32601, 'protocol.invalid_arguments', 'Unknown method', path='method')
                    catalog.validate(method, 'params', params)
                except ProtocolError as exc:
                    if method == 'study.ntop_bind' and isinstance(params, dict):
                        params.clear()
                    frame = encode(exc.reply(identifier))
                    if method in ('history.open', 'history.report_facts'):
                        jid = params.get('job_id') if isinstance(params, dict) and isinstance(params.get('job_id'), str) else None
                        events.put(('rejected_open', (jid, frame)))
                    else:
                        events.put(('reply', frame))
                    continue
                if method == 'sys.shutdown':
                    final_frame = encode(dict(jsonrpc='2.0', id=identifier, result={}))
                    break
                if method == 'protocol.hello' and VERSION not in params['protocols']:
                    error = ProtocolError(-32000, 'protocol.version_unsupported', 'No common protocol version')
                    status, final_frame = 2, encode(error.reply(identifier))
                    return
                events.put(('request', (identifier, method, params)))
        status = 0
    except ProtocolError as exc:
        status, final_frame = 2, encode(exc.reply(None))
    except OSError:
        status = 0
    finally:
        events.put(('eof', (status, final_frame)))

def _exception_reply(identifier, exc):
    if isinstance(exc, ProtocolError):
        return exc.reply(identifier)
    diagnostic = getattr(exc, 'diagnostic', None)
    if diagnostic is not None:
        return error_reply(identifier, -32000, diagnostic)
    traceback.print_exception(exc)
    return ProtocolError(-32603, 'internal.error', str(exc), exception=type(exc).__name__,
                         notes=getattr(exc, '__notes__', [])).reply(identifier)

def _reply_frame(identifier, message):
    try:
        return encode(message)
    except (TypeError, ValueError) as exc:
        return encode(ProtocolError(-32603, 'internal.error', str(exc),
                                    exception=type(exc).__name__, notes=[]).reply(identifier))

def _queries(catalog, args, queries, events, exchange=None, mesh_cache=None, build_fingerprint=None):
    from .query import warm_geometry
    while item := queries.get():
        identifier, method, params = item
        try:
            handler = catalog.handler(method)
            if method == 'protocol.hello':
                result = handler(catalog, args, exchange=exchange, build_fingerprint=build_fingerprint, **params)
            elif method.startswith('case.') or method == 'model.tpms_point':
                result = handler(**params, hx=getattr(args, 'desktop_physics', None) == 'hx-v1')
            else:
                result = handler(**params)
            message = dict(jsonrpc='2.0', id=identifier, result=result)
        except Exception as exc:
            message = _exception_reply(identifier, exc)
        try:
            frame = encode(message)
        except (TypeError, ValueError) as exc:
            if (exchange is not None and isinstance(message, dict) and 'result' in message
                    and isinstance(message['result'], dict)):
                rid = message['result'].get('resource_id')
                if isinstance(rid, str):
                    try:
                        exchange.release(rid)
                    except Exception:
                        pass
            frame = encode(ProtocolError(-32603, 'internal.error', str(exc),
                                         exception=type(exc).__name__, notes=[]).reply(identifier))
        events.put(('reply', frame))
        if method == 'protocol.hello':
            try:
                warm_geometry()
            except Exception:
                traceback.print_exc()

def _write(writer, data):
    remaining = memoryview(data)
    while remaining:
        remaining = remaining[writer.write(remaining):]

JOB_OBJECT_VARIABLE = 'TM1_JOB_OBJECT'
_WORKER_ENV = frozenset("""
    SYSTEMROOT WINDIR COMSPEC PATH PATHEXT SYSTEMDRIVE TEMP TMP TMPDIR USERPROFILE HOMEDRIVE HOMEPATH
    APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) COMMONPROGRAMFILES NUMBER_OF_PROCESSORS
    PROCESSOR_ARCHITECTURE LANG LC_ALL PYTHONPATH PYTHONHOME PYTHONUTF8 PYTHONDONTWRITEBYTECODE PYTHONIOENCODING
    PYTHONNOUSERSITE VIRTUAL_ENV OPENBLAS_NUM_THREADS MKL_NUM_THREADS OMP_NUM_THREADS NUMEXPR_NUM_THREADS
    TPMSHX_GEOMETRY_EXTENSION TPMSHX_PREPARATION_EXTENSION TPMSHX_RESULT_EXTENSION TPMSHX_NATIVE_SOLVER_EXTENSION
    TPMSHX_SOLVER_EXTENSION TM1_NATIVE_DIR
""".split())


def worker_env(env):
    """Copy only runtime inputs. The host must pass capabilities separately."""
    return {k: v for k, v in env.items() if k.upper() in _WORKER_ENV}


def child_env(env, *, mcp_routes=False):
    child = worker_env(env)
    if JOB_OBJECT_VARIABLE in env:
        child[JOB_OBJECT_VARIABLE] = env[JOB_OBJECT_VARIABLE]
    if mcp_routes:
        child['TM1_MCP_ROUTES'] = '1'
    return child

def desktop_child_env(env, job, *, study):
    # The desktop host clears the environment before it sets the parent limits.
    child = child_env(env)
    for key in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS'):
        child.pop(key, None)
    if study:
        child.update(HDF5_PLUGIN_PATH='', OMP_NUM_THREADS=str(job.record['cpu_limit']),
                     MKL_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1',
                     TORCH_EXTENSIONS_DIR=str(job.directory / 'torch-extensions'),
                     TORCH_HOME=str(job.directory / 'torch'))
    return child

class WindowsJob:
    def __init__(self, *, kill_on_close=False):
        import ctypes
        from ctypes import wintypes
        self.api = ctypes.WinDLL('kernel32', use_last_error=True)
        for name, argtypes, restype in (
                ('CreateJobObjectW', (wintypes.LPVOID, wintypes.LPCWSTR), wintypes.HANDLE),
                ('SetInformationJobObject', (wintypes.HANDLE, wintypes.INT, wintypes.LPVOID, wintypes.DWORD), wintypes.BOOL),
                ('AssignProcessToJobObject', (wintypes.HANDLE, wintypes.HANDLE), wintypes.BOOL),
                ('OpenProcess', (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE),
                ('TerminateJobObject', (wintypes.HANDLE, wintypes.UINT), wintypes.BOOL),
                ('CloseHandle', (wintypes.HANDLE,), wintypes.BOOL)):
            fn = getattr(self.api, name)
            fn.argtypes, fn.restype = argtypes, restype
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

        if kill_on_close:
            class BasicLimits(ctypes.Structure):
                _fields_ = [('per_process', ctypes.c_int64), ('per_job', ctypes.c_int64),
                            ('flags', wintypes.DWORD), ('minimum', ctypes.c_size_t), ('maximum', ctypes.c_size_t),
                            ('active', wintypes.DWORD), ('affinity', ctypes.c_size_t),
                            ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD)]

            class ExtendedLimits(ctypes.Structure):
                _fields_ = [('basic', BasicLimits), ('io', ctypes.c_uint64 * 6), ('memory', ctypes.c_size_t * 4)]

            limits = ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                error = ctypes.WinError(ctypes.get_last_error())
                self.close()
                raise error

    def assign(self, pid):
        """Attach a new process before the host sends any requests."""
        import ctypes
        process = self.api.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.api.CloseHandle(process)

    def popen_options(self):
        os.set_handle_inheritable(self.handle, True)
        return dict(startupinfo=subprocess.STARTUPINFO(lpAttributeList=dict(handle_list=[self.handle])),
                    env=dict(os.environ, **{JOB_OBJECT_VARIABLE: str(self.handle)}))

    def clear_inheritable(self):
        os.set_handle_inheritable(self.handle, False)

    def terminate(self, job_id):
        import ctypes
        if not self.api.TerminateJobObject(self.handle, 1):
            error = ctypes.WinError(ctypes.get_last_error())
            print(f'{job_id}: could not stop the Windows Job Object: {error}', file=sys.stderr, flush=True)

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None

@dataclass
class Child:
    process: subprocess.Popen
    group: WindowsJob | None
    deadline: float | None
    exit_code: int | None = None
    drained: bool = False
    arrival: float | None = None
    lock: Lock = field(default_factory=Lock)

    def arrive(self, incoming, item):
        with self.lock:
            if self.arrival is None:
                self.arrival = monotonic()
        incoming.put(item)

    def close_input(self):
        if not self.process.stdin.closed:
            self.process.stdin.close()

    def send(self, method, params):
        if self.process.stdin.closed:
            return
        try:
            _write(self.process.stdin, encode(dict(jsonrpc='2.0', method=method, params=params)))
        except OSError:
            self.close_input()

def _read_child(job_id, child, catalog, incoming):
    try:
        for method, params in private_notifications(child.process.stdout, FROM_CHILD, catalog):
            item = ('child', (job_id, method, params))
            if method == 'child.ready':
                child.arrive(incoming, item)
            else:
                incoming.put(item)
    except (OSError, ProtocolError):
        incoming.put(('child', (job_id, 'closed', {})))
    finally:
        incoming.put(('drained', (job_id,)))

def _wait_child(job_id, child, incoming):
    code = child.process.wait()
    child.arrive(incoming, ('exited', (job_id, code)))

class Service:
    def __init__(self, args, catalog, incoming, writer):
        from tm1.run_control.module_ports import RunControl, resolve_control
        from .field_exchange import FieldExchange
        from .job_store import JobStore
        from .surface_mesh import GeometryCache
        self.history = None
        self.studies = None
        self.build_fingerprint = None
        if getattr(args, 'desktop_workspace', None) is not None:
            from .history_store import HistoryStore, collect_build_fingerprint
            self.build_fingerprint = collect_build_fingerprint(args)
            self.history = HistoryStore(
                args.desktop_workspace,
                args.desktop_session,
                self.build_fingerprint,
                hx=getattr(args, 'desktop_physics', None) == 'hx-v1',
                allow_rebuild=True,
                lock_held=bool(getattr(args, 'desktop_lock_held', False)),
            )
        self.store = JobStore(args.job_store)
        self.exchange = FieldExchange()
        self.mesh_cache = GeometryCache()
        self.catalog = catalog
        self.incoming = incoming
        self.writer = writer
        self.children = {}
        self.settlements = {}
        self.helper = None
        self.helper_cancel = None
        self.closing = False
        self.final_status = 0
        self.next_recovery = 0.
        control = resolve_control(RunControl(native_library=args.native_library,
                                             native_table_directory=args.native_table_directory))
        self.host = dict(native_library=control.native_library, native_table_directory=control.native_table_directory)

        if self.history is not None:
            from .study_store import StudyStore
            self.history.job_store = self.store
            self.studies = StudyStore(self)

    def ensure_idle(self):
        if self.children or self.helper or self.store.recovering or self.closing or self.studies.active or self.studies.recovering:
            from .study_protocol import reject
            reject('busy')

    def ordinary(self, job_id):
        if self.studies and job_id in self.studies.jobs:
            raise ProtocolError(-32000, 'job.not_found', 'Job not found.')

    def client(self, frame):
        if not self.closing:
            try:
                _write(self.writer, frame)
            except OSError:
                self.close()

    def notify(self, event):
        if event and self.studies and event['job_id'] in self.studies.jobs:
            return
        if event is not None and not self.closing:
            self.client(encode(dict(jsonrpc='2.0', method='job.event', params=event)))

    def close(self):
        self.closing = True
        if hasattr(self, 'reads'):
            self.reads.cancel()
        if self.studies:
            self.studies.bindings.clear()
        if self.helper_cancel is not None:
            self.helper_cancel.cancel()
        for child in self.children.values():
            child.close_input()

    def snapshot_for_result(self, job_id):
        self.ordinary(job_id)
        if self.history is not None:
            auth = self.history.authorized_snapshot(job_id)
            if auth is not None:
                return auth
        job = self.store.get(job_id)
        if job.archive_required:
            raise ProtocolError(-32000, 'job.not_found', 'Reopen the archive before reading fields.', job_id=job_id)
        return job.snapshot()

    def _record_settled(self, job, *, defer_persist=False):
        if self.studies and job.job_id in self.studies.jobs:
            if job.job_id not in self.children:
                if defer_persist:
                    self.studies.settle(job, defer_persist=True)
                else:
                    self.studies.settle(job)
        elif self.history is not None:
            self.history.on_job_settled(job, self.settlements.get(job.job_id))
        self.store.trim()

    def start_helper(self, job):
        from .history_store import desktop_job_digest
        from .job_store import utc_now
        from .study_api import run_helper

        job.event('state', dict(state='running', started_utc=utc_now()))
        if job.record['args'].get('phase_preview'):
            from tm1.physical_models.tpms_phase import cancel_flag
            self.helper_cancel = cancel_flag()
        future = self.studies.helpers.submit(run_helper, job.directory, desktop_job_digest(job.record),
                                             self.build_fingerprint, self.host, self.helper_cancel)
        self.helper = job.job_id
        future.add_done_callback(lambda f: self.incoming.put(('helper_done', (job.job_id, f))))

    def finish_helper(self, job_id, future):
        from .job_store import failed, utc_now

        job = self.store.get(job_id)
        self.helper = None
        self.helper_cancel = None
        try:
            future.result()
        except Exception as exc:
            traceback.print_exc()
            code = exc.data['code'] if isinstance(exc, ProtocolError) else 'study.evidence_invalid'
            job.event('state', dict(failed('failed', code, '研究任务未通过校验。'), ended_utc=utc_now()))
        else:
            job.settle(0)
        self._record_settled(job, defer_persist=True)

    def spawn(self, job):
        from .job_store import failed, utc_now
        command = [sys.executable]
        if not getattr(sys, 'frozen', False):
            if self.history is not None:
                command.append('-B')
            command.append(str(Path(__file__).resolve().parents[4] / 'main.py'))
        command.extend(('worker', '--job-child', str(job.directory)))
        group = None
        try:
            if self.history is not None:
                from .compute_settings import require_capacity
                require_capacity(job.record['cpu_limit'])
            if os.name == 'nt':
                group = WindowsJob(kill_on_close=True)
                options = dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, **group.popen_options())
            else:
                options = dict(start_new_session=True)
            if self.history is not None:
                options['env'] = desktop_child_env(
                    options.get('env', os.environ), job, study=job.job_id in self.studies.jobs)
            else:
                options['env'] = child_env(options.get('env', os.environ), mcp_routes=self.catalog.mcp_routes)
            with (job.directory / 'child.log').open('ab') as log:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                           bufsize=0, close_fds=True, **options)
        except (OSError, ProtocolError) as error:
            if group is not None:
                group.close()
            code = error.data['code'] if isinstance(error, ProtocolError) else 'worker.child_start_failed'
            outcome = failed('failed', code, str(error))
            outcome['summary']['not_handed_off'] = True
            job.event('state', dict(outcome, ended_utc=utc_now(), exit_code=None))
            self._record_settled(job)
            return
        child = Child(process, group, monotonic() + 30.)
        self.children[job.job_id] = child
        try:
            if group is not None:
                group.clear_inheritable()
        except OSError as error:
            outcome = failed('failed', 'worker.child_start_failed', str(error))
            job.event('state', dict(outcome, ended_utc=utc_now(), exit_code=None))
            self._record_settled(job)
            process.kill()
            child.close_input()
            child.deadline = None
        else:
            job.event('control', dict(action='spawned', child_pid=process.pid))
        Thread(target=_read_child, args=(job.job_id, child, self.catalog, self.incoming),
               name='job-reader-' + job.job_id, daemon=True).start()
        Thread(target=_wait_child, args=(job.job_id, child, self.incoming),
               name='job-exit-' + job.job_id, daemon=True).start()

    def child_message(self, job_id, method, params):
        from .job_store import TERMINAL, utc_now
        job, child = self.store.get(job_id), self.children[job_id]
        if method == 'closed':
            child.close_input()
        elif job.revoked or job.state in TERMINAL:
            return
        elif method == 'child.ready':
            if job.state != 'submitted' or child.process.stdin.closed:
                child.close_input()
                return
            child.deadline = None
            self.notify(job.event('state', dict(state='running', started_utc=utc_now())))
            host = self.host
            if self.history is not None:
                from .history_store import desktop_job_digest
                host = dict(host, desktop_digest=desktop_job_digest(job.record))
                if self.studies and job_id in self.studies.jobs:
                    if job.record['args'].get('ntop_action'):
                        from .ntop_build import take_binding
                        private = take_binding(self.studies, job)
                        if not private:
                            child.close_input()
                            return
                        host['ntop_private'] = private
                    host['study'] = True
                    host['resume_build'] = self.build_fingerprint
                if self.history.hx or job.record['route'] == 'run.resume':
                    host['resume_build'] = self.build_fingerprint
            child.send('child.start', dict(pause_requested=job.values['pause_requested'],
                                           cancel_requested=job.values['cancel_requested'], host=host))
        elif method == 'child.event':
            if job.state != 'running' or params['type'] in ('state', 'control'):
                child.close_input()
                return
            if job.record['args'].get('ntop_action'):
                from .ntop_build import PHASES
                phase = params['data'].get('phase')
                if params['type'] == 'progress' and phase in PHASES:
                    job.event('progress', dict(phase=phase))
                return
            if params['type'] == 'runtime':
                job.runtime_update(params['data'])
                return
            self.notify(job.event(params['type'], params['data']))

    def child_exited(self, job_id, code):
        from .job_store import publish
        child = self.children[job_id]
        child.exit_code = code
        child.deadline = None  # An exited child cannot reach a revoked start.
        child.close_input()
        if child.group:
            child.group.terminate(job_id)
        elif os.name != 'nt':
            try:
                os.killpg(child.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        job = self.store.get(job_id)
        if job.revoked:
            publish(job.directory / 'reclaim.json', dict(state='confirmed', exit_code=code))
        if child.drained:
            self.child_exit(job_id)

    def child_drained(self, job_id):
        child = self.children[job_id]
        child.drained = True
        if child.exit_code is not None:
            self.child_exit(job_id)

    def child_exit(self, job_id):
        if self.history and job_id not in self.studies.jobs:
            prepared = self.history.prepare_settlement(job_id)
            if prepared:
                self.settlements[job_id] = prepared
                future = self.reads.io.submit(prepared.verify)
                future.add_done_callback(lambda f: self.incoming.put(('archive_done', (job_id, f))))
                return
        self._settle(job_id)

    def archive_done(self, job_id, future):
        try:
            if future.exception() is not None:
                self.settlements[job_id].info = None
            self._settle(job_id)
        finally:
            self.settlements.pop(job_id).pins.close()

    def _settle(self, job_id):
        child = self.children.pop(job_id)
        if child.group:
            child.group.close()
        job = self.store.get(job_id)
        event = job.settle(child.exit_code)
        if event is not None or self.studies and job_id in self.studies.jobs:
            self._record_settled(job, defer_persist=True)
        self.notify(event)

    def tick(self):
        now = monotonic()
        for job_id, child in self.children.items():
            with child.lock:
                if (child.deadline is None or now < child.deadline
                        or child.arrival is not None and child.arrival < child.deadline):
                    continue
                child.deadline = None
            job = self.store.get(job_id)
            self.notify(job.event('control', dict(action='start_revoked')))
            event = job.settle()
            if event is not None:
                self._record_settled(job, defer_persist=True)
            self.notify(event)
            child.process.kill()
            if child.group:
                child.group.terminate(job_id)
            child.close_input()
        if self.store.recovering and now >= self.next_recovery:
            for event in self.store.recover():
                self._record_settled(self.store.get(event['job_id']), defer_persist=True)
                self.notify(event)
            self.next_recovery = now + 1.
        if self.studies is not None:
            self.studies.retry_deferred()

    def action(self, job_id, action):
        from .job_store import TERMINAL
        job = self.store.get(job_id)
        if action not in job.values['supported_actions']:
            raise ProtocolError(-32000, 'job.action_unsupported', 'The route does not support this action', action=action)
        if self.history is not None and job.state == 'completed':
            # The job can finish while a desktop control request waits for the service.
            return job.snapshot()
        if job.state == 'lost' or job.state in TERMINAL:
            if action == 'pause':
                raise ProtocolError(-32000, 'job.state_conflict', 'The job cannot pause in this state', state=job.state)
        elif not job.values[action + '_requested']:
            self.notify(job.event('control', dict(action=action + '_requested')))
            if self.helper == job_id and action == 'cancel' and self.helper_cancel is not None:
                self.helper_cancel.cancel()
            else:
                self.children[job_id].send('child.' + action, {})
        return job.snapshot()

def check_worker_args(route, args):
    if route == 'quick_design.search' and 'output_dir' not in args:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'A worker job needs a new output_dir',
                            path='params.args.output_dir')

def submit(service, route, idempotency_key, cpu_limit, args=None, args_file=None):
    if getattr(service, 'history', None) is not None:
        raise ProtocolError(-32601, 'protocol.invalid_arguments', 'Use history.submit in desktop history mode.', path='method')
    if route not in service.catalog.routes:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Unknown job route', path='params.route')
    if args_file is not None:
        expected = Path('inputs', idempotency_key + '.json')
        if (Path(args_file) != expected or len(expected.parts) != 2
                or Path(idempotency_key).name != idempotency_key or expected.is_absolute()):
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid submit input path', path='params.args_file')
    try:
        if args_file is not None:
            args = decode_json((service.store.root / expected).read_bytes())
        service.catalog.validate(route, 'args', args)
    except (OSError, ValueError, RecursionError) as error:
        if args_file is None:
            raise
        raise ProtocolError(-32602, 'protocol.invalid_arguments', str(error), path='params.args_file') from error
    check_worker_args(route, args)
    job, created = service.store.accept(idempotency_key, route, args, cpu_limit)
    if created:
        service.spawn(job)
    return job.snapshot()

def pause(service, job_id):
    return service.action(job_id, 'pause')

def cancel(service, job_id):
    return service.action(job_id, 'cancel')

MESH = {'geometry.export_lattice_mesh', 'geometry.export_study_mesh', 'result.export_surface_mesh'}
FIELDS = {'result.export_field_block', 'result.export_field_group'}
ARCHIVE = {'history.open', 'history.report_facts', 'history.resume_check', 'history.parameters',
           'history.list', 'history.batch'}
STUDY_READ = {'study.list', 'study.open', 'study.detail'}


@dataclass
class Read:
    identifier: str
    method: str
    work: object = None
    history: object = None
    studies: object = None
    authorization: dict | None = None
    revoked: Event = field(default_factory=Event)
    view: tuple | None = None
    epoch: int = 0
    cancel: object = None


def _cancelled():
    return ProtocolError(-32000, 'mesh.cancelled', '晶格预览已取消。')


class Reads:
    """The service loop owns admission, snapshots, completion and cancellation."""

    def __init__(self, service, args):
        self.service = service
        self.hx = getattr(args, 'desktop_physics', None) == 'hx-v1'
        self.io = ThreadPoolExecutor(4, thread_name_prefix='archive-read')
        self.slow = ThreadPoolExecutor(1, thread_name_prefix='mesh-export')
        self.running = {}
        self.mesh = None
        self.waiting = deque()
        self.epochs = {}
        self.closing = False

    def _snapshot(self, read, params):
        jid = params.pop('job_id')
        if not isinstance(jid, str) or not jid:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid job id.', path='params.job_id')
        expected = params.get('expected_result_id')
        if (expected is not None or read.method == 'result.export_field_group') and (
                not isinstance(expected, str) or not expected):
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid result id.', path='params.expected_result_id')
        if read.method == 'result.export_field_group':
            from .field_exchange import FIELD_GROUPS
            if not isinstance(params['group'], str) or params['group'] not in FIELD_GROUPS:
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid field group.', path='params.group')
        snapshot = self.service.snapshot_for_result(jid)
        if '_archive' in snapshot:
            read.authorization = snapshot
            snapshot = dict(snapshot, _archive=dict(snapshot['_archive'], revoke=read.revoked.set))
        params['job_snapshot'] = snapshot

    def admit(self, identifier, method, params):
        from .surface_mesh import export_lattice_mesh, export_surface_mesh
        service = self.service
        read = Read(identifier, method)
        if self.closing or len(self.running) + len(self.waiting) >= 24:
            raise ProtocolError(-32000, 'block.busy', 'The read queue is full.')
        if method in ARCHIVE:
            from .history_store import HistoryRead
            handler = service.catalog.handler(method)
            read.history = HistoryRead(service.history, method, params)
            read.work = partial(read.history.execute, handler)
        elif method in STUDY_READ or method == 'geometry.export_study_mesh':
            from .study_store import StudyRead
            if not self.hx and method in MESH:
                raise ProtocolError(-32601, 'protocol.invalid_arguments', '研究晶格需要桌面相位能力。')
            read.studies = StudyRead(service.studies)
            if method in STUDY_READ:
                read.work = partial(service.catalog.handler(method), SimpleNamespace(studies=read.studies), **params)
        if method in FIELDS or method == 'result.export_surface_mesh':
            self._snapshot(read, params)
            if method in FIELDS:
                export = service.exchange.export_job if method == 'result.export_field_block' else service.exchange.export_group
                read.work = partial(export, **params)
        if method not in MESH:
            self._start(self.io, read)
            return

        if self.hx:
            from tm1.physical_models.tpms_phase import cancel_flag
            read.view = params.pop('generation', 0), params.pop('view_id', 'desktop')
            previous = self.epochs.get(read.view, 0)
            read.epoch = params.pop('epoch', previous + 1)
            if read.epoch <= previous:
                raise _cancelled()
            if not previous and len(self.epochs) >= 128:
                raise ProtocolError(-32000, 'block.busy', 'Too many mesh views.')
            self.epochs[read.view] = read.epoch
            read.cancel = params['cancel'] = cancel_flag()
            if self.mesh and self.mesh.view == read.view:
                self.mesh.cancel.cancel()
            for old in tuple(self.waiting):
                if old.view == read.view:
                    self.waiting.remove(old)
                    old.cancel.cancel()
                    service.client(encode(_cancelled().reply(old.identifier)))
        if method == 'geometry.export_study_mesh':
            handler = service.catalog.handler(method)

            def study_mesh():
                snapshot = read.studies.study_mesh(**params)
                if read.cancel.cancelled():
                    raise _cancelled()
                return handler(service.exchange, service.mesh_cache, snapshot=snapshot, phase=params['phase'],
                               detail=params['detail'], cancel=read.cancel)

            read.work = study_mesh
        elif method == 'geometry.export_lattice_mesh':
            read.work = partial(export_lattice_mesh, service.exchange, service.mesh_cache, hx=self.hx, **params)
        else:
            read.work = partial(export_surface_mesh, service.exchange, service.mesh_cache, **params)
        self.waiting.append(read)
        self._next()

    def _start(self, pool, read):
        future = pool.submit(read.work)
        self.running[future] = read
        future.add_done_callback(lambda f: self.service.incoming.put(('read_done', f)))

    def _next(self):
        if not self.closing and not self.mesh and self.waiting:
            self.mesh = self.waiting.popleft()
            self._start(self.slow, self.mesh)

    def finish(self, future):
        read = self.running.pop(future)
        service = self.service
        result = None
        try:
            try:
                result = future.result()
            finally:
                success = not self.closing and not future.cancelled() and future.exception() is None
                if read.history:
                    read.history.finish(service.history, success)
                if read.authorization is not None:
                    auth = read.authorization
                    jid = auth['job_id']
                    if read.revoked.is_set():
                        service.history._drop_authorization(jid, auth)
                    if success and service.history.authorized_snapshot(jid) is not auth:
                        raise ProtocolError(-32000, 'history.conflict', 'The archive authorization changed.')
                if read.studies and not self.closing:
                    read.studies.finish(service.studies, mesh=read.method in MESH, success=success)
            if self.closing or read.cancel is not None and read.cancel.cancelled():
                raise _cancelled()
            frame = encode(dict(jsonrpc='2.0', id=read.identifier, result=result))
        except Exception as error:
            if isinstance(result, dict) and isinstance(result.get('resource_id'), str):
                try:
                    service.exchange.release(result['resource_id'])
                except ProtocolError:
                    pass  # The exchange retains the reservation and retries on the next allocation.
            if self.closing:
                return
            failure = _cancelled() if read.cancel is not None and read.cancel.cancelled() else error
            frame = _reply_frame(read.identifier, _exception_reply(read.identifier, failure))
        finally:
            if self.mesh is read:
                self.mesh = None
                self._next()
        service.client(frame)

    def cancel(self):
        self.closing = True
        self.waiting.clear()
        if self.mesh and self.mesh.cancel is not None:
            self.mesh.cancel.cancel()
        for future in self.running:
            future.cancel()

    def close(self):
        self.cancel()
        for pool in (self.io, self.slow):
            pool.shutdown(wait=True, cancel_futures=True)
        for future in tuple(self.running):
            self.finish(future)


def serve(reader, writer, args):
    desktop_history = getattr(args, 'desktop_workspace', None) is not None
    os.environ.pop('TM1_NTOP_TOKEN', None)
    catalog = Catalog(desktop_history=desktop_history, desktop_hx=getattr(args, 'desktop_physics', None) == 'hx-v1',
                      mcp_routes=os.environ.pop('TM1_MCP_ROUTES', '') == '1')
    events, queries = Queue(), Queue(24)
    service = Service(args, catalog, events, writer)
    reads = service.reads = Reads(service, args)
    Thread(target=_read, args=(reader, catalog, events), name='client-reader', daemon=True).start()
    query_thread = Thread(
        target=_queries,
        args=(catalog, args, queries, events, service.exchange, service.mesh_cache, service.build_fingerprint),
        name='query',
        daemon=True,
    )
    query_thread.start()
    try:
        while not service.closing or service.children or service.helper or service.store.recovering:
            service.tick()
            if service.closing and not service.children and not service.helper and not service.store.recovering:
                break
            try:
                deadlines = (
                    [0.1]
                    if service.children
                    or service.store.recovering
                    or (service.studies and service.studies.has_deferred())
                    else []
                )
                if service.history:
                    deadlines.extend((service.history.field_pin_timeout(), service.studies.expire_previews()))
                kind, value = events.get(timeout=min((d for d in deadlines if d is not None), default=None))
            except Empty:
                continue
            service.tick()
            if kind == 'eof':
                service.final_status, frame = value
                if frame is not None:
                    service.client(frame)
                service.close()
            elif kind == 'archive_done':
                service.archive_done(*value)
            elif kind == 'read_done':
                reads.finish(value)
            elif kind == 'exited':
                service.child_exited(*value)
            elif kind == 'ntop_audited':
                service.studies.ntop_audited(*value, defer_persist=True)
            elif kind == 'audit_done':
                service.studies._complete_audit(*value)
            elif kind == 'helper_done':
                service.finish_helper(*value)
            elif kind == 'drained':
                service.child_drained(*value)
            elif kind == 'child':
                service.child_message(*value)
            elif kind == 'reply':
                service.client(value)
            elif kind == 'rejected_open':
                jid, frame = value
                if jid is not None and service.history is not None:
                    service.history.revoke_authorization(jid)
                service.client(frame)
            elif not service.closing:
                identifier, method, params = value
                try:
                    if method in ARCHIVE | STUDY_READ | FIELDS | MESH:
                        reads.admit(identifier, method, params)
                        continue
                    if method == 'result.release_block':
                        service.client(encode(dict(jsonrpc='2.0', id=identifier, result=service.exchange.release(**params))))
                        continue
                    if not method.startswith(('job.', 'history.', 'study.')):
                        try:
                            queries.put_nowait((identifier, method, params))
                        except Full as exc:
                            raise ProtocolError(-32000, 'block.busy', 'The query queue is full.') from exc
                        continue
                    if method == 'history.rebuild' and any(r.history for r in reads.running.values()):
                        raise ProtocolError(-32000, 'history.conflict', 'Wait for archive reads before rebuilding.')
                    if service.studies:
                        if method.startswith('job.'):
                            service.ordinary(params.get('job_id'))
                        if method in ('history.rebuild', 'history.set_hidden') or (
                                method == 'history.compute_settings' and params.get('action') == 'save' and service.studies.active):
                            service.ensure_idle()
                    result = catalog.handler(method)(service, **params)
                    message = dict(jsonrpc='2.0', id=identifier, result=result)
                    frame = encode(message)
                except Exception as error:
                    if method in ('history.open', 'history.report_facts') and service.history is not None:
                        jid = params.get('job_id')
                        if isinstance(jid, str):
                            service.history.revoke_authorization(jid)
                    if method.startswith('study.ntop_') and not isinstance(error, ProtocolError):
                        error = ProtocolError(-32603, 'study.internal', '建模请求失败。')
                    frame = _reply_frame(identifier, _exception_reply(identifier, error))
                service.client(frame)
        return service.final_status
    finally:
        reads.close()
        while not queries.empty():
            try:
                queries.get_nowait()
            except Empty:
                break
        queries.put(None)
        query_thread.join()
        if service.history is not None:
            service.studies.close()
            service.history.close()
        service.store.close()
        service.mesh_cache.clear()
        service.exchange.close()
