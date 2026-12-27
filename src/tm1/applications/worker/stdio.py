import argparse
import os
from pathlib import Path
import signal
import sys

def private_pipes(log):
    reader, writer = os.dup(0), os.dup(1)
    for fd in (reader, writer):
        os.set_inheritable(fd, False)
    if os.name == 'nt':
        import msvcrt
        for fd in (reader, writer):
            msvcrt.setmode(fd, os.O_BINARY)
    with open(os.devnull, 'rb') as source, log.open('ab') as output:
        os.dup2(source.fileno(), 0)
        os.dup2(output.fileno(), 1)
        os.dup2(output.fileno(), 2)
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        set_handle = ctypes.WinDLL('kernel32', use_last_error=True).SetStdHandle
        set_handle.argtypes = (wintypes.DWORD, wintypes.HANDLE)
        set_handle.restype = wintypes.BOOL
        for fd, kind in enumerate((-10, -11, -12)):
            if not set_handle(kind, msvcrt.get_osfhandle(fd)):
                raise ctypes.WinError(ctypes.get_last_error())
    sys.stdout = open(1, 'w', encoding='utf-8', buffering=1, closefd=False)
    sys.stderr = open(2, 'w', encoding='utf-8', buffering=1, closefd=False)
    return os.fdopen(reader, 'rb', buffering=0), os.fdopen(writer, 'wb', buffering=0)

def join_job_object():
    import ctypes
    from ctypes import wintypes
    handle = int(os.environ.pop('TM1_JOB_OBJECT'))
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    api.AssignProcessToJobObject.restype = wintypes.BOOL
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    try:
        if not api.AssignProcessToJobObject(handle, api.GetCurrentProcess()):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        api.CloseHandle(handle)

def main(argv):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    parser = argparse.ArgumentParser(description='Start the TM1 worker.')
    entry = parser.add_mutually_exclusive_group(required=True)
    entry.add_argument('--job-store', type=Path)
    entry.add_argument('--job-child', type=Path)
    parser.add_argument('--native-library')
    parser.add_argument('--native-table-directory')
    parser.add_argument('--desktop-workspace', type=Path)
    parser.add_argument('--desktop-session')
    parser.add_argument('--desktop-engine-commit')
    parser.add_argument('--desktop-physics', choices=['hx-v1'])
    args = parser.parse_args(argv)
    if args.desktop_workspace is not None and args.job_child is None:
        for key in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'OMP_NUM_THREADS'):
            os.environ[key] = '1'
    if args.desktop_physics:
        if args.desktop_workspace is None or args.job_child is not None:
            parser.error('--desktop-physics requires a desktop host')
        from tm1.cpp_interface import extensions
        extensions.require_desktop_hx_capability(solver_path=args.native_library)
        extensions.require_phase_capability()
    if args.job_child is not None:
        if args.desktop_workspace is not None or args.desktop_session is not None or args.desktop_engine_commit is not None:
            parser.error('--desktop-workspace, --desktop-session, and --desktop-engine-commit require --job-store')
        if os.name == 'nt':
            join_job_object()
        reader, writer = private_pipes(args.job_child / 'child.log')
        from .job_child import run
        with writer:
            return run(reader, writer, args.job_child)
    if (args.desktop_workspace is None) != (args.desktop_session is None):
        parser.error('--desktop-workspace and --desktop-session must be provided together')
    if args.desktop_engine_commit is not None and args.desktop_workspace is None:
        parser.error('--desktop-engine-commit requires --desktop-workspace')
    if args.desktop_workspace is not None:
        import stat
        from tm1.file_io.output_lock import LockBusy, hold_lock
        from .history_store import _ensure_local_subtree, _is_reparse_or_symlink, _require_session_id

        raw_root = args.desktop_workspace
        if _is_reparse_or_symlink(raw_root) or _is_reparse_or_symlink(args.job_store):
            parser.error('--desktop-workspace and --job-store cannot be symlinks or reparse points')
        root = raw_root.resolve()
        sid = _require_session_id(args.desktop_session, '--desktop-session')
        expected_store = root / 'v1' / 'runs' / sid / 'jobs'
        _ensure_local_subtree(root, expected_store, allow_missing_tail=True)
        if args.job_store.resolve() != expected_store:
            parser.error('--job-store must match <desktop-workspace>/v1/runs/<desktop-session>/jobs')

        root.mkdir(parents=True, exist_ok=True)
        lock_path = root / 'worker.lock'
        if _is_reparse_or_symlink(lock_path):
            parser.error('worker.lock cannot be a symlink or reparse point')
        try:
            lock_cm = hold_lock(lock_path)
            lock_cm.__enter__()
        except LockBusy:
            sys.stderr.write('Another Worker holds this desktop workspace (worker.lock).\n')
            return 3
        try:
            # Desktop mode requires an empty fresh session jobs directory before creating logs or JobStore.
            if expected_store.exists() and any(expected_store.iterdir()):
                sys.stderr.write('Desktop session jobs directory must be empty.\n')
                return 3
            log_path = expected_store / 'worker.log'
            _ensure_local_subtree(root, log_path, allow_missing_tail=True)
            if log_path.exists():
                st = os.lstat(log_path)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    sys.stderr.write('worker.log must be a local unlinked regular file.\n')
                    return 3
            expected_store.mkdir(parents=True, exist_ok=True)
            reader, writer = private_pipes(log_path)
            args.desktop_lock_held = True
            from .control import serve
            with writer:
                return serve(reader, writer, args)
        finally:
            lock_cm.__exit__(None, None, None)

    args.job_store.mkdir(parents=True, exist_ok=True)
    reader, writer = private_pipes(args.job_store / 'worker.log')
    from .control import serve
    with writer:
        return serve(reader, writer, args)
