from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
from threading import Event, Lock, Thread, Timer
from time import monotonic
import traceback

from tm1.applications.protocol.catalog import Catalog, MCP_ROUTES
from tm1.applications.protocol.envelope import private_notifications, TO_CHILD
from tm1.applications.protocol.framing import encode, ProtocolError
from tm1.file_io.output_lock import hold_lock, hold_output_dir, LockBusy
from tm1.file_io.text_file import read_json
from tm1.run_control.module_ports import RunControl
from .job_store import SAMPLES, bounded_event_data, failed, publish, supported_actions

@dataclass
class RouteContext:
    control: RunControl
    pause_check: Callable[[], bool] | None
    emit: Callable[[str, dict], None] | None
    locks: ExitStack
    cli: bool = False
    job_directory: Path | None = None
    output_directory: Path | None = field(default=None, init=False)
    cause: Exception | None = field(default=None, init=False)
    runtime: Callable[[dict], None] | None = None
    output_digests: dict[str, str] = field(default_factory=dict, init=False)
    phase_cancel: object | None = None
    commit_lock: object | None = None
    set_design_cancel: Callable | None = None
    adjoint_attempt: dict | None = None

    def lock_output(self, directory, *, new):
        self.locks.enter_context(hold_output_dir(directory, new=new, cli=self.cli))
        self.output_directory = Path(directory)

class ChildChannel:
    def __init__(self, stream):
        self.stream = stream
        self.lock = Lock()
        self.parent_lost = Event()
        self.phase_cancel = None
        self.last = {}
        self.samples = {}
        self.timers = {}

    def send(self, method, params):
        with self.lock:
            self._send(method, params)

    def _send(self, method, params):
        if self.parent_lost.is_set():
            return
        data = memoryview(encode(dict(jsonrpc='2.0', method=method, params=params)))
        try:
            while data:
                data = data[self.stream.write(data):]
        except OSError:
            self.parent_lost.set()
            if self.phase_cancel is not None:
                self.phase_cancel.cancel()

    def _sample(self, kind):
        with self.lock:
            self.timers.pop(kind, None)
            if kind in self.samples:
                self._send('child.event', dict(type=kind, data=self.samples.pop(kind)))
                self.last[kind] = monotonic()

    def emit(self, kind, data):
        data = bounded_event_data(data)
        if kind == 'update' and 'last_committed_seq' in data:
            # Stage changes also change the allowed controls. Never delay them behind a timer.
            self.send('child.event', dict(type=kind, data=data))
            return
        if kind not in SAMPLES:
            self.send('child.event', dict(type=kind, data=data))
            return
        with self.lock:
            self.samples[kind] = data
            if kind in self.timers:
                return
            now = monotonic()
            delay = self.last.get(kind, now - 1) + 0.1 - now
            if delay <= 0:
                self._send('child.event', dict(type=kind, data=self.samples.pop(kind)))
                self.last[kind] = now
            else:
                timer = Timer(delay, self._sample, args=(kind,))
                timer.daemon = True
                self.timers[kind] = timer
                timer.start()

    def terminal(self):
        with self.lock:
            for timer in self.timers.values():
                timer.cancel()
            self.samples.clear()
            self._send('child.terminal', {})

def verified_job(directory, expected, build, host):
    from types import SimpleNamespace
    from .history_store import _read_bounded_json, collect_build_fingerprint, desktop_job_digest

    job = _read_bounded_json(directory, directory / 'job.json')
    if desktop_job_digest(job) != expected:
        raise ValueError('The accepted job changed.')
    if build is not None:
        actual = collect_build_fingerprint(SimpleNamespace(**host, desktop_engine_commit=build['engine_commit'],
                                                            desktop_physics=build.get('desktop_physics')))
        if actual != build:
            raise ValueError('The active native build changed.')
        if build.get('desktop_physics') == 'hx-v1' and job['route'] == 'run.full':
            from .case_config import require_executable
            from .query import preflight
            config = job['args']['config']
            require_executable(config)
            evidence = preflight(config, hx=True)['calibration_evidence']
            physics = job['args']['physics']
            if (physics['resources_sha256'] != build['resources_sha256']
                    or physics['evidence_sha256'] != evidence['overall']['evidence_sha256']):
                raise ValueError('The accepted physics changed.')
    return job

def run(reader, writer, directory):
    os.environ.pop("TM1_NTOP_TOKEN", None)
    catalog = Catalog(mcp_routes=os.environ.pop("TM1_MCP_ROUTES", "") == "1")
    channel = ChildChannel(writer)
    start, pause, cancel = Event(), Event(), Event()
    commit_lock = Lock()
    host = {}
    phase_cancel = None
    design_cancel = None
    interrupt_trial = False

    def set_design_cancel(token, *, trial=False):
        nonlocal design_cancel, interrupt_trial
        with commit_lock:
            design_cancel, interrupt_trial = token, trial
            if token and (cancel.is_set() or channel.parent_lost.is_set() or (trial and pause.is_set())):
                token.cancel()

    def stop():
        with commit_lock:
            cancel.set()
            if design_cancel:
                design_cancel.cancel()
        if phase_cancel is not None:
            phase_cancel.cancel()

    def receive():
        try:
            for method, params in private_notifications(reader, TO_CHILD, catalog):
                if method == 'child.start':
                    if start.is_set():
                        break
                    host.update(params['host'])
                    params['host'].clear()
                    if params['pause_requested']:
                        pause.set()
                    if params['cancel_requested']:
                        stop()
                    start.set()
                elif method == 'child.pause':
                    with commit_lock:
                        pause.set()
                        if interrupt_trial and design_cancel:
                            design_cancel.cancel()
                else:
                    stop()
        except (OSError, ProtocolError):
            pass
        finally:
            channel.parent_lost.set()
            with commit_lock:
                if design_cancel:
                    design_cancel.cancel()
            if phase_cancel is not None:
                phase_cancel.cancel()
            start.set()

    with ExitStack() as lifecycle:
        try:
            lifecycle.enter_context(hold_lock(directory / 'child.lock'))
        except LockBusy:
            reader.close()
            return 0
        Thread(target=receive, name='job-control-reader', daemon=True).start()
        channel.send('child.ready', {})
        if channel.parent_lost.is_set():
            start.set()
        start.wait()
        if not host:
            publish(directory / 'terminal.json',
                    failed('interrupted', 'worker.child_not_started', 'The parent ended before child.start'))
            return 0
        private = host.pop('ntop_private', None)
        expected = host.pop('desktop_digest', None)
        study = host.pop('study', False)
        build = host.pop('resume_build', None)
        if expected is not None:
            try:
                job = verified_job(directory, expected, build, host)
            except Exception:
                publish(directory / 'terminal.json',
                        failed('failed', 'history.invalid', 'The accepted job or native build changed.'))
                channel.terminal()
                return 0
        else:
            job = read_json(directory / 'job.json')
        mcp = job['route'] in MCP_ROUTES
        if mcp:
            try:
                if study or expected or private is not None:
                    raise ValueError
                catalog.validate(job['route'], 'args', job['args'])
            except (ValueError, ProtocolError):
                publish(directory / 'terminal.json', failed('failed', 'protocol.invalid_arguments', 'Invalid job route.'))
                channel.terminal()
                return 0
        action = job['args'].get('ntop_action')
        if action or private is not None:
            if not (action in ('check', 'build') and study and expected and build and private
                    and build.get('desktop_physics') == 'hx-v1' and job['route'] == 'optimization.export_ntop'
                    and job['args'].get('desktop_study') is True):
                publish(directory / 'terminal.json', failed('failed', 'study.invalid', '建模请求无效。'))
                channel.terminal()
                return 0
        adjoint = job['route'] in ('optimization.study', 'optimization.resume') and (
            job['args'].get('adjoint_study') or job['args'].get('kind') == 'adjoint')
        if adjoint and host.get('native_library'):
            os.environ['TPMSHX_NATIVE_SOLVER_EXTENSION'] = str(host['native_library'])
        if action or mcp or (adjoint and job['args'].get('adjoint_qc')):
            from tm1.physical_models.tpms_phase import cancel_flag
            phase_cancel = channel.phase_cancel = cancel_flag()
            if cancel.is_set() or channel.parent_lost.is_set():
                phase_cancel.cancel()
        actions = supported_actions(job['route'], job['args'])

        def cancelled():
            return cancel.is_set() or channel.parent_lost.is_set() and 'pause' not in actions and 'cancel' in actions

        def paused():
            return not cancelled() and (pause.is_set() or channel.parent_lost.is_set() and 'pause' in actions)

        control = RunControl(**host, cpu_threads=job['cpu_limit'], cancel_check=cancelled)
        control = replace(control, iteration=lambda label: channel.emit('iteration', dict(label=label)),
                          outer_iteration=lambda i, n: channel.emit(
                              'outer_iteration', dict(index=i, max=n, iteration=i, total=n)))
        context = RouteContext(control, paused, channel.emit, lifecycle, job_directory=directory, phase_cancel=phase_cancel,
                               commit_lock=commit_lock, set_design_cancel=set_design_cancel)
        if expected is not None:
            from .compute_settings import require_capacity
            try:
                require_capacity(job['cpu_limit'])
                if control.native_cpu_threads() != job['cpu_limit']:
                    raise ValueError('Native thread limit differs.')
            except (ProtocolError, ValueError):
                outcome = failed('failed', 'history.cpu_unavailable', '当前可用线程不足，无法兑现原任务线程设置。')
                outcome['summary']['not_handed_off'] = True
                publish(directory / 'terminal.json', outcome)
                channel.terminal()
                return 0
            context.runtime = lambda data: channel.emit('runtime', data)
        try:
            if study and expected is not None:
                from .study_api import execute
                outcome = execute(job, context, build, private)
            else:
                outcome = catalog.handler(job['route'])(job['args'], context)
            if not action and outcome['state'] == 'failed' and context.cause is not None:
                traceback.print_exception(context.cause)
        except Exception as error:
            if action:
                outcome = failed('failed', 'study.output_invalid', '建模请求失败。')
            else:
                traceback.print_exception(error)
                outcome = failed('failed', 'internal.error', str(error), type=type(error).__name__)
        if adjoint:
            with commit_lock:
                if cancel.is_set():
                    outcome = dict(state='cancelled', outputs={}, summary={}, error=None)
                elif channel.parent_lost.is_set():
                    outcome = failed('interrupted', 'worker.child_disconnected', 'Worker disconnected')
                publish(directory / 'terminal.json', outcome)
        else:
            publish(directory / 'terminal.json', outcome)
        channel.terminal()
    return 0
