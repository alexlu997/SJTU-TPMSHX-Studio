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
    args = parser.parse_args(argv)
    if args.job_child is not None:
        if args.desktop_workspace is not None or args.desktop_session is not None:
            parser.error('--desktop-workspace and --desktop-session require --job-store')
        if os.name == 'nt':
            join_job_object()
        reader, writer = private_pipes(args.job_child / 'child.log')
        from .job_child import run
        with writer:
            return run(reader, writer, args.job_child)
    if (args.desktop_workspace is None) != (args.desktop_session is None):
        parser.error('--desktop-workspace and --desktop-session must be provided together')
    if args.desktop_workspace is not None:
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
    args.job_store.mkdir(parents=True, exist_ok=True)
    reader, writer = private_pipes(args.job_store / 'worker.log')
    from .control import serve
    with writer:
        return serve(reader, writer, args)
