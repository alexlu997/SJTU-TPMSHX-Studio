# Generated from src/tm1/applications/ntop/bridge.py. Edit the source only.
# Run python engineering/scripts/generate_ntop_remote.py to update this file.
"""Standalone HTTP bridge and CLI client for remote headless nTopCL builds.

Uses only the Python standard library so a single file copy runs directly on a
Windows workstation hosting nTop Automate (`ntopcl.exe`) without installing tm1.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
import csv
import ctypes as ct
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
from http import HTTPStatus
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid
import zipfile

PROTOCOL_VERSION = 'tm1.ntop-remote/1'
DEFAULT_PORT = 8765
DEFAULT_TIMEOUT_S = 1800
DEFAULT_MAX_UPLOAD_BYTES = 512 << 20
DEFAULT_KEEP_JOBS = 20
MAX_STATUS_BYTES = 2 << 20


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _is_safe_filename(name: str, *, suffix: str = '') -> bool:
    if not isinstance(name, str) or not name or name in ('.', '..') or name.startswith('.') or '..' in name:
        return False
    if any(ch in name for ch in '/\\:\x00\r\n\t'):
        return False
    if (name.endswith((' ', '.')) or any(ord(c) < 32 or c in '<>"|?*' for c in name)
            or name.split('.')[0].rstrip().upper() in {'AUX', 'CON', 'PRN', 'NUL', 'CONIN$', 'CONOUT$'}
            or re.fullmatch(r'(?i)(COM|LPT)[0-9¹²³]', name.split('.')[0].rstrip())):
        return False
    if suffix and not name.lower().endswith(suffix.lower()):
        return False
    return True


def _resolve_template(templates_dir: Path, name: str) -> Path:
    if not _is_safe_filename(name, suffix='.ntop'):
        raise ValueError(f'Invalid template name: {name!r}')
    root = templates_dir.resolve()
    candidate = root / name
    if not candidate.is_file() or not _ordinary(candidate):
        raise FileNotFoundError(f'Template not found: {name}')
    return candidate


_AXIS_INDEX = {'x': 0, 'y': 1, 'z': 2}
_V2_BASE_NAMES = (
    'Lfield.csv',
    'tfield.csv',
    'geometry.csv',
    'controls.csv',
    'ports.csv',
    'phase_x.csv',
    'phase_y.csv',
    'phase_z.csv',
    'grad_phase_x.csv',
    'grad_phase_y.csv',
    'grad_phase_z.csv',
    'ntop_formula_zh.md',
    'ntop_mapping.json',
    'provenance.json',
)
_V2_IMPLICIT_NAMES = (*_V2_BASE_NAMES[:-2], 'tpms_implicit.csv', *_V2_BASE_NAMES[-2:])


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1 << 20):
            hasher.update(chunk)
    return hasher.hexdigest()


def _is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in '0123456789abcdef' for ch in value)


def _canonical_json_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _hash_file_with_size(path: Path) -> tuple[int, str]:
    hasher = hashlib.sha256()
    total = 0
    with path.open('rb') as stream:
        while chunk := stream.read(1 << 20):
            total += len(chunk)
            hasher.update(chunk)
    return total, hasher.hexdigest()


def _stable_template_identity(path: Path) -> tuple[tuple[int, int, int, int], int, float, str]:
    for _ in range(2):
        if not _ordinary(path):
            raise ValueError('template_mismatch')
        st1 = path.stat()
        key1 = (st1.st_dev, st1.st_ino, st1.st_size, st1.st_mtime_ns)
        nbytes, digest = _hash_file_with_size(path)
        if not _ordinary(path):
            raise ValueError('template_mismatch')
        st2 = path.stat()
        key2 = (st2.st_dev, st2.st_ino, st2.st_size, st2.st_mtime_ns)
        if key1 == key2 and nbytes == st1.st_size:
            return key1, nbytes, st1.st_mtime, digest
    raise ValueError('template_mismatch')


def _list_templates(templates_dir: Path) -> list[dict[str, Any]]:
    root = templates_dir.resolve()
    if not root.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not _is_safe_filename(entry.name, suffix='.ntop'):
            continue
        try:
            if not _ordinary(entry):
                continue
            _, nbytes, mtime, digest = _stable_template_identity(entry)
        except (FileNotFoundError, ValueError):
            continue
        rows.append({
            'name': entry.name,
            'bytes': nbytes,
            'sha256': digest,
            'mtime_utc': datetime.fromtimestamp(mtime, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        })
    return rows


def _extract_zip_safely(zip_bytes, dest_dir, *, max_uncompressed_bytes):
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted = []
    names = set()
    total = 0
    source = io.BytesIO(zip_bytes) if isinstance(zip_bytes, bytes) else zip_bytes
    with zipfile.ZipFile(source, 'r') as archive:
        if len(archive.infolist()) > 128:
            raise ValueError('Too many ZIP entries')
        for info in archive.infolist():
            name = info.filename
            total += info.file_size
            if (not _is_safe_filename(name) or name != info.orig_filename or name.casefold() in names
                    or info.file_size < 0 or info.file_size > DEFAULT_MAX_UPLOAD_BYTES
                    or total > max_uncompressed_bytes or info.flag_bits & 1
                    or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                    or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError('Invalid ZIP entry')
            names.add(name.casefold())
            with archive.open(info, 'r') as src, (dest_dir / name).open('xb') as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
                if dst.tell() != info.file_size:
                    raise ValueError('Invalid ZIP size')
            extracted.append(name)
    return sorted(extracted)


def _zip_directory(source_dir: Path) -> bytes:
    buf = io.BytesIO()
    root = source_dir.resolve()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for path in sorted(root.rglob('*')):
            if path.is_file():
                archive.write(path, arcname=path.relative_to(root).as_posix())
    return buf.getvalue()


@contextmanager
def _open_verified_output_file(path: Path, *, expected_bytes: int, expected_sha256: str):
    """Open an output file under read-only pinning, verify size + SHA-256, and yield chunked bytes from the same handle."""
    if type(expected_bytes) is not int or expected_bytes < 0 or not _is_sha256_hex(expected_sha256):
        raise ValueError('output_invalid')
    if sys.platform == 'win32':
        kernel = ct.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.restype = ct.c_void_p
        create.argtypes = [ct.c_wchar_p, ct.c_uint32, ct.c_uint32, ct.c_void_p, ct.c_uint32, ct.c_uint32, ct.c_void_p]
        close = kernel.CloseHandle
        close.restype = ct.c_uint32
        close.argtypes = [ct.c_void_p]
        get_info = kernel.GetFileInformationByHandle
        get_info.restype = ct.c_uint32
        get_info.argtypes = [ct.c_void_p, ct.POINTER(_BY_HANDLE_FILE_INFORMATION)]
        read_file = kernel.ReadFile
        read_file.restype = ct.c_uint32
        read_file.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_uint32), ct.c_void_p]
        set_ptr = kernel.SetFilePointerEx
        set_ptr.restype = ct.c_uint32
        set_ptr.argtypes = [ct.c_void_p, ct.c_int64, ct.POINTER(ct.c_int64), ct.c_uint32]

        # FILE_SHARE_READ excludes write, delete, rename, and replace for the full verification + stream window.
        handle = create(str(path), 0x80000000, 0x00000001, None, 3, 0x00200000, None)
        if not handle or handle == ct.c_void_p(-1).value:
            err = ct.get_last_error()
            if err in (2, 3):
                raise FileNotFoundError(err, 'not found', str(path))
            # Distinguish explicit non-ordinary objects (directories/symlinks/reparse/hardlinks)
            # from transient sharing/permission errors on an ordinary file.
            try:
                lst = path.lstat()
            except FileNotFoundError:
                raise FileNotFoundError(err, 'not found', str(path)) from None
            except OSError:
                raise OSError(err, 'cannot open file', str(path)) from None
            reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
            if (
                (getattr(lst, 'st_file_attributes', 0) & reparse_flag)
                or stat.S_ISLNK(lst.st_mode)
                or not stat.S_ISREG(lst.st_mode)
                or lst.st_nlink != 1
            ):
                raise ValueError('output_invalid')
            raise OSError(err, 'cannot open file', str(path))
        try:
            info = _BY_HANDLE_FILE_INFORMATION()
            if not get_info(handle, ct.byref(info)):
                raise OSError(ct.get_last_error(), 'stat failed', str(path))
            if (info.dwFileAttributes & (0x10 | 0x400)) or info.nNumberOfLinks != 1:
                raise ValueError('output_invalid')
            actual_size = (info.nFileSizeHigh << 32) | info.nFileSizeLow
            if actual_size != expected_bytes:
                raise ValueError('output_invalid')
            hasher = hashlib.sha256()
            chunk_buf = ct.create_string_buffer(1 << 20)
            nread = ct.c_uint32(0)
            total = 0
            while True:
                if not read_file(handle, chunk_buf, len(chunk_buf), ct.byref(nread), None):
                    raise OSError(ct.get_last_error(), 'read failed', str(path))
                if nread.value == 0:
                    break
                hasher.update(memoryview(chunk_buf)[:nread.value])
                total += nread.value
            if total != expected_bytes or not hmac.compare_digest(hasher.hexdigest(), expected_sha256):
                raise ValueError('output_invalid')
            if not set_ptr(handle, 0, None, 0):
                raise OSError(ct.get_last_error(), 'seek failed', str(path))

            def _iter_win_chunks():
                sent = 0
                while True:
                    if not read_file(handle, chunk_buf, len(chunk_buf), ct.byref(nread), None):
                        raise OSError(ct.get_last_error(), 'read failed', str(path))
                    if nread.value == 0:
                        break
                    sent += nread.value
                    yield bytes(memoryview(chunk_buf)[:nread.value])
                if sent != expected_bytes:
                    raise OSError('short read while streaming verified output')

            yield _iter_win_chunks()
        finally:
            close(handle)
        return

    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != expected_bytes:
            raise ValueError('output_invalid')
        hasher = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1 << 20):
            total += len(chunk)
            hasher.update(chunk)
        if total != expected_bytes or not hmac.compare_digest(hasher.hexdigest(), expected_sha256):
            raise ValueError('output_invalid')
        os.lseek(fd, 0, os.SEEK_SET)

        def _iter_posix_chunks():
            sent = 0
            while chunk := os.read(fd, 1 << 20):
                sent += len(chunk)
                yield chunk
            if sent != expected_bytes:
                raise OSError('short read while streaming verified output')

        yield _iter_posix_chunks()
    finally:
        os.close(fd)


def _zip_verified_manifest(outputs_dir: Path, manifest: list[dict[str, Any]]) -> bytes:
    if not manifest:
        raise FileNotFoundError('No deliverable output files')
    root = outputs_dir.resolve()
    if not _ordinary(root, directory=True):
        raise ValueError('output_invalid')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for item in manifest:
            name = item.get('name')
            expected_bytes = item.get('bytes')
            expected_sha = item.get('sha256')
            if (not isinstance(name, str) or not _is_safe_filename(name)
                    or type(expected_bytes) is not int or expected_bytes < 0
                    or not isinstance(expected_sha, str) or not _is_sha256_hex(expected_sha)):
                raise ValueError('output_invalid')
            candidate = root / name
            with _open_verified_output_file(
                candidate, expected_bytes=expected_bytes, expected_sha256=expected_sha
            ) as chunks:
                raw = b''.join(chunks)
            archive.writestr(name, raw)
    return buf.getvalue()


def _substitute_placeholders(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        out = value
        for token, replacement in mapping.items():
            if token in out:
                out = out.replace(token + '/', replacement + os.sep)
                out = out.replace(token, replacement)
        return out
    if isinstance(value, list):
        return [_substitute_placeholders(item, mapping) for item in value]
    if isinstance(value, dict):
        return {k: _substitute_placeholders(v, mapping) for k, v in value.items()}
    return value


def _render_inputs_payload(
    raw_inputs: Any,
    *,
    input_dir: Path,
    output_dir: Path,
    job_dir: Path,
) -> dict[str, Any]:
    if not isinstance(raw_inputs, dict):
        raise ValueError('inputs must be a JSON object matching nTopCL -j schema')
    for entry in raw_inputs.get('inputs', []):
        if not isinstance(entry, dict):
            raise ValueError('Invalid input')
        value = entry.get('value')
        if entry.get('type') == 'file_path' or isinstance(value, str) and ('{{' in value or any(c in value for c in '/\\:')):
            if not isinstance(value, str):
                raise ValueError('Invalid path')
            prefix, _, name = value.partition('/')
            if not _is_safe_filename(name) or prefix not in ('{{INPUT_DIR}}', '{{OUTPUT_DIR}}'):
                raise ValueError('Invalid bound path')
            if prefix == '{{INPUT_DIR}}' and not _ordinary(input_dir / name):
                raise ValueError('Missing input')
    mapping = {
        '{{INPUT_DIR}}': str(input_dir.resolve()),
        '{{OUTPUT_DIR}}': str(output_dir.resolve()),
        '{{JOB_DIR}}': str(job_dir.resolve()),
    }
    return _substitute_placeholders(raw_inputs, mapping)


class Cancelled(RuntimeError):
    """The caller stopped the operation."""


def checkpoint(cancel=None):
    if cancel is not None and cancel():
        raise Cancelled('cancelled')


@contextmanager
def license_slot(lock, cancel=None):
    while not lock.acquire(timeout=0.05):
        checkpoint(cancel)
    try:
        checkpoint(cancel)
        yield
    finally:
        lock.release()


def _child_env(cwd):
    keep = {'SYSTEMROOT', 'WINDIR', 'HOMEDRIVE', 'HOMEPATH', 'USERPROFILE', 'PROGRAMDATA',
            'APPDATA', 'LOCALAPPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'COMMONPROGRAMFILES'}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env['TEMP'] = env['TMP'] = str(cwd)
    if os.name == 'nt':
        env['PATH'] = os.path.join(os.environ['SystemRoot'], 'System32')
    return env


def _windows_process(argv, cwd, streams, timeout_s, cancel):
    """Assign a suspended process to a private job before it can create children."""
    import msvcrt

    ptr, dword, word = ct.c_void_p, ct.c_uint32, ct.c_uint16
    size, wide = ct.c_size_t, ct.c_wchar_p
    api = ct.WinDLL('kernel32', use_last_error=True)

    def call(name, result, types, *args):
        fn = getattr(api, name)
        fn.argtypes, fn.restype = types, result
        return fn(*args)

    def require(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())

    class Startup(ct.Structure):
        _fields_ = [
            ('cb', dword), ('reserved', ptr), ('desktop', ptr), ('title', ptr),
            ('position_size_chars_fill', dword * 7), ('flags', dword), ('show', word),
            ('reserved_size', word), ('reserved_data', ptr),
            ('stdin', ptr), ('stdout', ptr), ('stderr', ptr), ('attributes', ptr),
        ]

    class Process(ct.Structure):
        _fields_ = [('process', ptr), ('thread', ptr), ('pid', dword), ('tid', dword)]

    class BasicLimits(ct.Structure):
        _fields_ = [('time', ct.c_int64 * 2), ('flags', dword), ('working_set', size * 2),
                    ('active', dword), ('affinity', size), ('priority', dword), ('scheduling', dword)]

    class Limits(ct.Structure):
        _fields_ = [('basic', BasicLimits), ('io', ct.c_uint64 * 6), ('memory', size * 4)]

    class Accounting(ct.Structure):
        _fields_ = [('time', ct.c_int64 * 4), ('faults', dword), ('total', dword),
                    ('active', dword), ('terminated', dword)]

    with ExitStack() as stack:
        def own(handle):
            require(handle)
            stack.callback(call, 'CloseHandle', dword, [ptr], handle)
            return handle

        job = own(call('CreateJobObjectW', ptr, [ptr, wide], None, None))
        limits = Limits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        require(call('SetInformationJobObject', dword, [ptr, dword, ptr, dword],
                     job, 9, ct.byref(limits), ct.sizeof(limits)))
        length = size()
        init_args = [ptr, dword, dword, ptr]
        call('InitializeProcThreadAttributeList', dword, init_args, None, 1, 0, ct.byref(length))
        require(length.value)
        attributes = ct.create_string_buffer(length.value)
        require(call('InitializeProcThreadAttributeList', dword, init_args,
                     attributes, 1, 0, ct.byref(length)))
        stack.callback(call, 'DeleteProcThreadAttributeList', None, [ptr], attributes)
        handles = (ptr * 3)(*(msvcrt.get_osfhandle(f.fileno()) for f in streams))
        startup = Startup()
        startup.cb = ct.sizeof(startup)
        startup.flags = 0x100  # STARTF_USESTDHANDLES
        startup.stdin, startup.stdout, startup.stderr = handles
        startup.attributes = ct.addressof(attributes)
        require(call('UpdateProcThreadAttribute', dword, [ptr, dword, size, ptr, size, ptr, ptr],
                     attributes, 0, 0x20002, handles, ct.sizeof(handles), None, None))
        proc = Process()
        env = _child_env(cwd)
        block = ct.create_unicode_buffer(''.join(f'{k}={env[k]}\0' for k in sorted(env, key=str.upper)) + '\0')
        command = ct.create_unicode_buffer(subprocess.list2cmdline(argv))
        # CREATE_SUSPENDED | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
        flags = 0x4 | 0x08000000 | 0x80000 | 0x400
        try:
            for h in handles:
                os.set_handle_inheritable(h, True)
            require(call('CreateProcessW', dword, [wide, wide, ptr, ptr, dword, dword, ptr, wide, ptr, ptr],
                         argv[0], command, None, None, True, flags, block, str(cwd),
                         ct.byref(startup), ct.byref(proc)))
        finally:
            for f in streams:
                f.close()
        process, thread = own(proc.process), own(proc.thread)
        if not call('AssignProcessToJobObject', dword, [ptr, ptr], job, process):
            error = ct.WinError(ct.get_last_error())
            require(call('TerminateProcess', dword, [ptr, dword], process, 1))
            require(call('WaitForSingleObject', dword, [ptr, dword], process, 5000) == 0)
            raise error
        try:
            checkpoint(cancel)
            require(call('ResumeThread', dword, [ptr], thread) == 1)
            end = time.monotonic() + timeout_s
            while True:
                checkpoint(cancel)
                status = call('WaitForSingleObject', dword, [ptr, dword], process, 50)
                if status == 0:
                    code = dword()
                    require(call('GetExitCodeProcess', dword, [ptr, ptr], process, ct.byref(code)))
                    return code.value
                require(status == 258)
                if time.monotonic() >= end:
                    raise TimeoutError('build_timeout')
        finally:
            # ActiveProcesses can reach zero before the last process handle signals.
            # Pin the current membership before termination and wait for both conditions.
            capacity = 32
            handles_to_wait = [process]
            try:
                while True:
                    ids = ct.create_string_buffer(8 + capacity * ct.sizeof(size))
                    if call('QueryInformationJobObject', dword, [ptr, dword, ptr, dword, ptr],
                            job, 3, ids, len(ids), None):
                        break
                    require(ct.get_last_error() == 234 and capacity < (1 << 20))
                    capacity *= 2
                count = dword.from_buffer(ids, 4).value
                for pid in (size * count).from_buffer(ids, 8):
                    if pid == proc.pid:
                        continue
                    child = call('OpenProcess', ptr, [dword, dword, dword], 0x101000, False, pid)
                    if not child and ct.get_last_error() == 87:
                        continue
                    own(child)
                    member = dword()
                    require(call('IsProcessInJob', dword, [ptr, ptr, ptr], child, job, ct.byref(member)))
                    if member.value:
                        handles_to_wait.append(child)
            finally:
                require(call('TerminateJobObject', dword, [ptr, dword], job, 1))
            end = time.monotonic() + 10
            for h in handles_to_wait:
                timeout = max(0, int((end - time.monotonic()) * 1000))
                if call('WaitForSingleObject', dword, [ptr, dword], h, timeout) != 0:
                    raise RuntimeError('cancel_unknown')
            info = Accounting()
            while True:
                require(call('QueryInformationJobObject', dword, [ptr, dword, ptr, dword, ptr],
                             job, 1, ct.byref(info), ct.sizeof(info), None))
                if info.active == 0:
                    break
                if time.monotonic() >= end:
                    raise RuntimeError('cancel_unknown')
                time.sleep(0.01)


def _posix_process(argv, cwd, streams, timeout_s, cancel):
    with subprocess.Popen(argv, cwd=cwd, stdin=streams[0], stdout=streams[1], stderr=streams[2],
                          start_new_session=True, env=_child_env(cwd)) as proc:
        try:
            end = time.monotonic() + timeout_s
            while proc.poll() is None:
                checkpoint(cancel)
                if time.monotonic() >= end:
                    raise TimeoutError('build_timeout')
                time.sleep(0.05)
            return proc.returncode
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _run_process(argv, cwd, *, timeout_s, cancel=None):
    """Drain both pipes to EOF. Keep at most 64 KiB per pipe."""
    checkpoint(cancel)
    argv = [str(arg) for arg in argv]
    if not Path(argv[0]).is_absolute() or any('\0' in arg for arg in argv):
        raise ValueError('engine_unavailable')
    limit = 65536
    captured = [bytearray(), bytearray()]
    over_limit = threading.Event()
    threads = []

    def drain(fd, dest):
        with os.fdopen(fd, 'rb', buffering=0) as pipe:
            while chunk := pipe.read(16384):
                if len(dest) + len(chunk) > limit:
                    over_limit.set()
                dest.extend(chunk[:limit - len(dest)])

    try:
        with ExitStack() as stack:
            streams = [stack.enter_context(open(os.devnull, 'rb'))]
            for buf in captured:
                reader, writer = os.pipe()
                streams.append(stack.enter_context(os.fdopen(writer, 'wb', buffering=0)))
                worker = threading.Thread(target=drain, args=(reader, buf), daemon=True)
                worker.start()
                threads.append(worker)
            runner = _windows_process if os.name == 'nt' else _posix_process
            code = runner(argv, cwd, streams, timeout_s, cancel)
    finally:
        for worker in threads:
            worker.join(10)
            if worker.is_alive():
                raise RuntimeError('cancel_unknown')
    if over_limit.is_set() and argv[-1] == '--version':
        raise ValueError('engine_unavailable')
    return code, *(bytes(buf) for buf in captured)


def engine_version(argv, cwd, *, cancel=None):
    code, out, err = _run_process([*argv, '--version'], cwd, timeout_s=10, cancel=cancel)
    if code != 0 or len(out) + len(err) > 65536:
        raise ValueError('engine_unavailable')
    return (out or err).decode('utf-8').strip()


def _ordinary(path, *, directory=False):
    info = path.lstat()
    return (not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1))


def read_json(data):
    """Reject duplicate keys and nonfinite JSON numbers."""
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate JSON key')
            result[key] = value
        return result

    def number(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError('Non-finite JSON value')
        return value

    return json.loads(data.decode('utf-8') if isinstance(data, bytes) else data,
                      object_pairs_hook=unique, parse_float=number, parse_constant=number)


def _bounded_json(path, limit=1 << 20):
    if not _ordinary(path) or not 0 < path.stat().st_size <= limit:
        raise ValueError('output_invalid')
    with path.open('rb') as src:
        raw = src.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('output_invalid')
    return read_json(raw)


def snapshot_template(source, target, *, expected_sha256='', expected_bytes=None):
    if not _ordinary(source) or (expected_bytes is not None and source.stat().st_size != expected_bytes):
        raise ValueError('template_mismatch')
    with source.open('rb') as src, target.open('xb') as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    digest = _sha256_file(target)
    if (not target.stat().st_size or digest != _sha256_file(source)
            or (expected_sha256 and digest != expected_sha256)
            or (expected_bytes is not None and target.stat().st_size != expected_bytes)):
        raise ValueError('template_mismatch')
    return digest


def inspect_schema(argv, template, work_dir, *, expected_sha256='', expected_bytes=None, cancel=None):
    with tempfile.TemporaryDirectory(prefix='schema-', dir=work_dir) as tmp:
        directory = Path(tmp)
        snapshot = directory / template.name
        digest = snapshot_template(template, snapshot, expected_sha256=expected_sha256, expected_bytes=expected_bytes)
        code, _, _ = _run_process([*argv, '-v', '2', '-t', snapshot], directory, timeout_s=120, cancel=cancel)
        if _sha256_file(snapshot) != digest:
            raise ValueError('template_mismatch')
        return {
            'protocol': PROTOCOL_VERSION, 'template': template.name, 'template_sha256': digest,
            'exit_code': code, 'log': '',
            'input_template': _bounded_json(directory / 'input_template.json') if not code else None,
            'output_template': _bounded_json(directory / 'output_template.json') if not code else None,
        }


def collect_manifest(directory):
    files = []
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        if not _ordinary(path) or not _is_safe_filename(path.name):
            raise ValueError('output_invalid')
        files.append({'name': path.name, 'bytes': path.stat().st_size, 'sha256': _sha256_file(path)})
    return files


def execute_notebook(argv, job_dir, template_name, template_sha256, *, save_notebook=True,
                     timeout_s=DEFAULT_TIMEOUT_S, cancel=None, before_launch=None, after_launch=None):
    """Run a private snapshot. The input document and output directory must be fresh."""
    checkpoint(cancel)
    outputs = job_dir / 'outputs'
    source = job_dir / 'template_snapshot.ntop'
    if (not _is_safe_filename(template_name, suffix='.ntop') or not _ordinary(source)
            or _sha256_file(source) != template_sha256 or not _ordinary(outputs, directory=True)
            or any(outputs.iterdir()) or not _ordinary(job_dir / 'input.json')):
        raise ValueError('output_invalid')
    notebook = source
    if save_notebook:
        notebook = outputs / template_name
        snapshot_template(source, notebook, expected_sha256=template_sha256)
    cmd = [*argv, '-v', '2', '-j', job_dir / 'input.json', '-o', outputs / 'output.json']
    if save_notebook:
        cmd.append('-s')
    if before_launch is not None:
        before_launch()
    code, out, err = _run_process([*cmd, notebook], job_dir, timeout_s=timeout_s, cancel=cancel)
    checkpoint(cancel)
    if after_launch is not None:
        after_launch()
    if not code and save_notebook and (
            not _ordinary(notebook) or not notebook.stat().st_size or _sha256_file(notebook) == template_sha256):
        raise ValueError('output_invalid')
    return code, out[:65536], err[:65536]


@dataclass
class JobRecord:
    job_id: str
    template: str
    save_notebook: bool
    state: str = 'queued'
    created_utc: str = field(default_factory=_utc_now)
    started_utc: str | None = None
    finished_utc: str | None = None
    exit_code: int | None = None
    error: str | None = None
    job_dir: Path = Path()
    template_sha256: str = ''
    build_artifact: bool = True
    artifact_zip: Path | None = None
    artifact_bytes: int = 0
    artifact_sha256: str = ''
    output_files: list[dict[str, Any]] = field(default_factory=list)
    output_json: Any = None
    _retry_output: bool = field(default=False, init=False)
    log_tail: str = ''
    cancel_requested: bool = False
    request_id: str = ''
    manifest_digest: str = ''

    def public_view(self) -> dict[str, Any]:
        deliverable = _deliverable_manifest(self)
        zip_size = _safe_ordinary_size(self.artifact_zip) if deliverable else None
        has_zip = (
            zip_size is not None
            and self.artifact_bytes > 0
            and bool(self.artifact_sha256)
            and zip_size == self.artifact_bytes
        )
        return {
            'protocol': PROTOCOL_VERSION,
            'job_id': self.job_id,
            **({'request_id': self.request_id, 'manifest_digest': self.manifest_digest} if self.request_id else {}),
            'template': self.template,
            'template_sha256': self.template_sha256,
            'save_notebook': self.save_notebook,
            'state': self.state,
            'created_utc': self.created_utc,
            'started_utc': self.started_utc,
            'finished_utc': self.finished_utc,
            'exit_code': self.exit_code,
            'error': self.error,
            'artifact_ready': bool(deliverable),
            'artifact_bytes': zip_size if has_zip else 0,
            'output_files': list(self.output_files),
            'output_json': self.output_json,
            'log_tail': self.log_tail,
        }


def _safe_ordinary_size(path: Path | None) -> int | None:
    """Return size of an ordinary single-link file only if a lightweight non-blocking read-open succeeds."""
    if path is None:
        return None
    if sys.platform == 'win32':
        kernel = ct.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.restype = ct.c_void_p
        create.argtypes = [ct.c_wchar_p, ct.c_uint32, ct.c_uint32, ct.c_void_p, ct.c_uint32, ct.c_uint32, ct.c_void_p]
        close = kernel.CloseHandle
        close.restype = ct.c_uint32
        close.argtypes = [ct.c_void_p]
        get_info = kernel.GetFileInformationByHandle
        get_info.restype = ct.c_uint32
        get_info.argtypes = [ct.c_void_p, ct.POINTER(_BY_HANDLE_FILE_INFORMATION)]
        handle = create(str(path), 0x80000000, 0x00000001, None, 3, 0x00200000, None)
        if not handle or handle == ct.c_void_p(-1).value:
            return None
        try:
            info = _BY_HANDLE_FILE_INFORMATION()
            if not get_info(handle, ct.byref(info)):
                return None
            if (info.dwFileAttributes & (0x10 | 0x400)) or info.nNumberOfLinks != 1:
                return None
            return (info.nFileSizeHigh << 32) | info.nFileSizeLow
        finally:
            close(handle)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        return st.st_size
    except OSError:
        return None
    finally:
        os.close(fd)


def _deliverable_manifest(rec: JobRecord) -> list[dict[str, Any]]:
    if rec.state == 'completed' and rec.exit_code == 0 and rec.output_files:
        return list(rec.output_files)
    if (rec.state == 'failed' and type(rec.exit_code) is int and rec.exit_code != 0
            and not rec.request_id and rec.output_files):
        return [m for m in rec.output_files if m.get('name') == 'ntopcl.log']
    return []


def request_digest(manifest, inputs, stage, template, digest, save=True, artifact=False):
    return _canonical_json_sha256([sorted(manifest, key=lambda item: item['name']), _canonical_json_sha256(inputs),
                                   stage, template, digest, save, artifact])


class RequestConflict(ValueError):
    pass


class SchemaBusy(RuntimeError):
    pass


class EngineUnavailable(RuntimeError):
    pass


class _EngineIdentityError(RuntimeError):
    pass


_JOB_ID = re.compile(r'[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}')
_SCHEMA_CACHE_MAX_ENTRIES = 32
_SCHEMA_CACHE_MAX_BYTES = 4 << 20
_WARMUP_BACKOFF_S = (1.0, 2.0, 5.0)


class _FILETIME(ct.Structure):
    _fields_ = [('dwLowDateTime', ct.c_uint32), ('dwHighDateTime', ct.c_uint32)]


class _BY_HANDLE_FILE_INFORMATION(ct.Structure):
    _fields_ = [
        ('dwFileAttributes', ct.c_uint32),
        ('ftCreationTime', _FILETIME),
        ('ftLastAccessTime', _FILETIME),
        ('ftLastWriteTime', _FILETIME),
        ('dwVolumeSerialNumber', ct.c_uint32),
        ('nFileSizeHigh', ct.c_uint32),
        ('nFileSizeLow', ct.c_uint32),
        ('nNumberOfLinks', ct.c_uint32),
        ('nFileIndexHigh', ct.c_uint32),
        ('nFileIndexLow', ct.c_uint32),
    ]


def _win_final_path_to_launch_str(final_path: str) -> str:
    if final_path.startswith('\\\\?\\UNC\\'):
        plain = '\\\\' + final_path[8:]
    elif final_path.startswith('\\\\?\\'):
        plain = final_path[4:]
    else:
        plain = final_path
    p = Path(plain)
    if not p.is_absolute():
        raise _EngineIdentityError('engine_unverifiable')
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
    for part in (*reversed(p.parents), p):
        if part == part.parent:
            continue
        try:
            info = part.lstat()
        except OSError:
            raise _EngineIdentityError('engine_unverifiable') from None
        if (getattr(info, 'st_file_attributes', 0) & reparse_flag) or stat.S_ISLNK(info.st_mode):
            raise _EngineIdentityError('engine_unverifiable')
    return final_path if len(plain) >= 248 and final_path.startswith('\\\\?\\') else plain


def _win_pin_and_identify_file(path: Path, stack: ExitStack) -> tuple[tuple[str, tuple[int, int, int, int], str], str]:
    kernel = ct.WinDLL('kernel32')
    create = kernel.CreateFileW
    create.restype = ct.c_void_p
    create.argtypes = [ct.c_wchar_p, ct.c_uint32, ct.c_uint32, ct.c_void_p, ct.c_uint32, ct.c_uint32, ct.c_void_p]
    close = kernel.CloseHandle
    close.restype = ct.c_uint32
    close.argtypes = [ct.c_void_p]
    get_info = kernel.GetFileInformationByHandle
    get_info.restype = ct.c_uint32
    get_info.argtypes = [ct.c_void_p, ct.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    get_final = kernel.GetFinalPathNameByHandleW
    get_final.restype = ct.c_uint32
    get_final.argtypes = [ct.c_void_p, ct.c_wchar_p, ct.c_uint32, ct.c_uint32]
    read_file = kernel.ReadFile
    read_file.restype = ct.c_uint32
    read_file.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_uint32), ct.c_void_p]

    # Hold a non-inheritable FILE_SHARE_READ handle (excludes write, delete, rename/replace).
    handle = create(str(path), 0x80000000, 0x00000001, None, 3, 0x00200000, None)
    if not handle or handle == ct.c_void_p(-1).value:
        raise _EngineIdentityError('engine_unverifiable')
    stack.callback(close, handle)

    info = _BY_HANDLE_FILE_INFORMATION()
    if not get_info(handle, ct.byref(info)):
        raise _EngineIdentityError('engine_unverifiable')
    if (info.dwFileAttributes & (0x10 | 0x400)) or info.nNumberOfLinks != 1:
        raise _EngineIdentityError('engine_unverifiable')

    name_buf = ct.create_unicode_buffer(32768)
    nchars = get_final(handle, name_buf, len(name_buf), 0)
    if not (0 < nchars < len(name_buf)):
        raise _EngineIdentityError('engine_unverifiable')
    launch_str = _win_final_path_to_launch_str(name_buf.value)

    expected_size = (info.nFileSizeHigh << 32) | info.nFileSizeLow
    hasher = hashlib.sha256()
    chunk_buf = ct.create_string_buffer(1 << 20)
    nread = ct.c_uint32(0)
    total = 0
    while True:
        if not read_file(handle, chunk_buf, len(chunk_buf), ct.byref(nread), None):
            raise _EngineIdentityError('engine_unverifiable')
        if nread.value == 0:
            break
        hasher.update(memoryview(chunk_buf)[:nread.value])
        total += nread.value
    if total != expected_size:
        raise _EngineIdentityError('engine_unverifiable')

    file_index = (info.nFileIndexHigh << 32) | info.nFileIndexLow
    mtime_ft = (info.ftLastWriteTime.dwHighDateTime << 32) | info.ftLastWriteTime.dwLowDateTime
    ident = (name_buf.value, (info.dwVolumeSerialNumber, file_index, expected_size, mtime_ft), hasher.hexdigest())
    return ident, launch_str


def _posix_pin_and_identify_file(
    path: Path, stack: ExitStack, *, follow_symlink: bool = False
) -> tuple[tuple[str, tuple[int, int, int, int], str], str]:
    target = path.resolve() if follow_symlink else path
    flags = os.O_RDONLY | (0 if follow_symlink else getattr(os, 'O_NOFOLLOW', 0))
    try:
        fd = os.open(target, flags)
    except OSError:
        raise _EngineIdentityError('engine_unverifiable') from None
    stack.callback(os.close, fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise _EngineIdentityError('engine_unverifiable')
        resolved = target.resolve(strict=True)
        lst = os.lstat(resolved)
        if (lst.st_dev, lst.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
            raise _EngineIdentityError('engine_unverifiable')
        hasher = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1 << 20):
            total += len(chunk)
            hasher.update(chunk)
        if total != st.st_size:
            raise _EngineIdentityError('engine_unverifiable')
        ident = (str(resolved), (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns), hasher.hexdigest())
        return ident, str(resolved)
    except OSError:
        raise _EngineIdentityError('engine_unverifiable') from None


def _normalize_extra_args(extra_args: list[str]) -> tuple[tuple[str, str], ...]:
    """Classify and freeze file-like extra args as absolute paths once at runtime startup."""
    specs: list[tuple[str, str]] = []
    for raw in extra_args:
        arg = str(raw)
        if not arg:
            specs.append(('arg', arg))
            continue
        try:
            Path(arg).lstat()
        except (FileNotFoundError, NotADirectoryError):
            if any(ch in arg for ch in ('/', '\\', ':')) or arg in ('.', '..'):
                specs.append(('file', os.path.abspath(arg)))
            else:
                specs.append(('arg', arg))
        except OSError:
            specs.append(('unverifiable', arg))
        else:
            specs.append(('file', os.path.abspath(arg)))
    return tuple(specs)


@contextmanager
def _pin_engine_files(ntopcl_exe: str, extra_arg_specs: tuple[tuple[str, str], ...]):
    """Pin the executable and all file-like extra arguments and yield (identity, pinned_argv)."""
    resolved_exe = shutil.which(ntopcl_exe) or ntopcl_exe
    exe_path = Path(resolved_exe)
    with ExitStack() as stack:
        if sys.platform == 'win32':
            exe_id, exe_launch = _win_pin_and_identify_file(exe_path, stack)
        else:
            exe_id, exe_launch = _posix_pin_and_identify_file(exe_path, stack, follow_symlink=True)
        arg_ids = []
        pinned_argv = [exe_launch]
        for kind, val in extra_arg_specs:
            if kind == 'unverifiable':
                raise _EngineIdentityError('engine_unverifiable')
            if kind == 'file':
                arg_path = Path(val)
                if sys.platform == 'win32':
                    fid, launch_val = _win_pin_and_identify_file(arg_path, stack)
                else:
                    fid, launch_val = _posix_pin_and_identify_file(arg_path, stack, follow_symlink=False)
                arg_ids.append(('file', val, fid))
                pinned_argv.append(launch_val)
            else:
                arg_ids.append(('arg', val))
                pinned_argv.append(val)
        yield (exe_id, tuple(arg_ids)), pinned_argv


def _probe_engine_identity(ntopcl_exe: str, extra_arg_specs: tuple[tuple[str, str], ...]) -> tuple | None:
    try:
        with _pin_engine_files(ntopcl_exe, extra_arg_specs) as (identity, _):
            return identity
    except (_EngineIdentityError, OSError):
        return None


def _valid_schema_payload(result: dict[str, Any]) -> bool:
    in_tpl = result.get('input_template')
    out_tpl = result.get('output_template')
    if not isinstance(in_tpl, dict) or not isinstance(in_tpl.get('inputs'), list):
        return False
    for entry in in_tpl['inputs']:
        if not isinstance(entry, dict) or not isinstance(entry.get('name'), str) or not entry['name'].strip():
            return False
    if isinstance(out_tpl, dict):
        outputs = out_tpl.get('outputs')
        if not isinstance(outputs, list):
            return False
        return all(isinstance(item, dict) for item in outputs)
    if isinstance(out_tpl, list):
        return all(isinstance(item, dict) for item in out_tpl)
    return False


class BridgeRuntime:
    """Single-worker queue executing headless nTopCL builds on a workstation."""

    def __init__(
        self,
        *,
        ntopcl_exe: str,
        templates_dir: Path,
        work_dir: Path,
        token: str,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        keep_jobs: int = DEFAULT_KEEP_JOBS,
        extra_ntop_args: list[str] | None = None,
    ) -> None:
        _check_token(token)
        resolved_exe = shutil.which(ntopcl_exe) or ntopcl_exe
        self.ntopcl_exe = os.path.abspath(resolved_exe)
        self.templates_dir = templates_dir.resolve()
        self.work_dir = work_dir.resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.timeout_s = max(10, int(timeout_s))
        self.max_upload_bytes = max(1 << 20, int(max_upload_bytes))
        self.keep_jobs = max(1, int(keep_jobs))
        self._extra_arg_specs = _normalize_extra_args(list(extra_ntop_args or []))
        self.extra_ntop_args = [val for _, val in self._extra_arg_specs]
        self._lock = threading.Lock()
        self._ntop_lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._schema_lock = threading.Lock()
        self._probes_cv = threading.Condition(self._schema_lock)
        self._closed = threading.Event()
        self._active_probes = 0
        self._jobs: dict[str, JobRecord] = {}
        self._order: list[str] = []
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._engine_busy = False
        self._engine_generation = 0
        self._pinned_engine_identity: tuple | None = None
        self._engine_invalidated = False
        self._warmup_failures = 0
        self._next_warmup_at = 0.0
        self._schema_cache: OrderedDict[str, tuple[tuple, bytes]] = OrderedDict()
        self._schema_cache_bytes = 0
        self._health_snapshot: dict[str, Any] = {
            'ntopcl_version': 'unavailable',
            'templates_count': self._count_templates_fast(),
            'busy': False,
            'queue_depth': 0,
            'jobs': {'queued': 0, 'running': 0, 'completed': 0, 'failed': 0, 'cancelled': 0},
        }
        self._warmup_engine_version(initial=True)
        self._worker = threading.Thread(target=self._run_loop, name='ntop-bridge-worker', daemon=True)
        self._worker.start()

    def _count_templates_fast(self) -> int:
        if not self.templates_dir.is_dir():
            return 0
        count = 0
        try:
            for path in self.templates_dir.iterdir():
                if _is_safe_filename(path.name, suffix='.ntop') and _ordinary(path):
                    count += 1
        except OSError:
            return 0
        return count

    def _warmup_engine_version(self, *, initial: bool = False, cancel=None) -> str:
        def _cancelled() -> bool:
            return self._closed.is_set() or (bool(cancel()) if cancel else False)

        if _cancelled():
            return 'unavailable'
        if not initial:
            with self._probes_cv:
                if self._closed.is_set():
                    return 'unavailable'
                self._active_probes += 1
        try:
            if initial:
                if not self._ntop_lock.acquire(blocking=True):
                    return 'busy'
            else:
                if self._has_queued_or_running_jobs() or not self._ntop_lock.acquire(blocking=False):
                    return 'busy'
            try:
                with self._schema_lock:
                    if self._engine_invalidated or self._closed.is_set():
                        return 'unavailable'
                    if self._pinned_engine_identity is not None and self._engine_generation >= 1:
                        return 'ok'
                    if not initial and time.monotonic() < self._next_warmup_at:
                        return 'unavailable'
                self._set_engine_busy(True)
                try:
                    with _pin_engine_files(self.ntopcl_exe, self._extra_arg_specs) as (pre_id, pinned_argv):
                        version = engine_version(
                            pinned_argv,
                            self.work_dir,
                            cancel=_cancelled,
                        )
                        post_id = _probe_engine_identity(self.ntopcl_exe, self._extra_arg_specs)
                except (_EngineIdentityError, OSError, RuntimeError, ValueError, Cancelled):
                    version = 'unavailable'
                    pre_id = None
                    post_id = None
                if (
                    version
                    and version != 'unavailable'
                    and pre_id is not None
                    and post_id == pre_id
                    and not _cancelled()
                ):
                    with self._schema_lock:
                        if self._engine_invalidated or self._closed.is_set():
                            return 'unavailable'
                        self._pinned_engine_identity = post_id
                        self._engine_generation = max(1, self._engine_generation + 1)
                        self._warmup_failures = 0
                        self._next_warmup_at = 0.0
                    with self._health_lock:
                        self._health_snapshot = {**self._health_snapshot, 'ntopcl_version': version}
                    return 'ok'
                with self._schema_lock:
                    if not initial:
                        delay = _WARMUP_BACKOFF_S[min(self._warmup_failures, len(_WARMUP_BACKOFF_S) - 1)]
                        self._warmup_failures += 1
                        self._next_warmup_at = time.monotonic() + delay
                with self._health_lock:
                    self._health_snapshot = {**self._health_snapshot, 'ntopcl_version': 'unavailable'}
                return 'unavailable'
            finally:
                self._set_engine_busy(False)
                self._ntop_lock.release()
        finally:
            if not initial:
                with self._probes_cv:
                    self._active_probes -= 1
                    self._probes_cv.notify_all()

    def _set_engine_busy(self, busy: bool) -> None:
        with self._health_lock:
            self._engine_busy = bool(busy)
            jobs = self._health_snapshot['jobs']
            self._health_snapshot = {
                **self._health_snapshot,
                'busy': bool(self._engine_busy or jobs['running'] > 0 or jobs['queued'] > 0),
            }

    def _sync_health_locked(self) -> None:
        states = {'queued': 0, 'running': 0, 'completed': 0, 'failed': 0, 'cancelled': 0}
        for rec in self._jobs.values():
            if rec.state in states:
                states[rec.state] += 1
        with self._health_lock:
            self._health_snapshot = {
                **self._health_snapshot,
                'jobs': states,
                'queue_depth': states['queued'],
                'busy': bool(self._engine_busy or states['running'] > 0 or states['queued'] > 0),
            }

    def update_templates_count(self, count: int) -> None:
        with self._health_lock:
            self._health_snapshot = {**self._health_snapshot, 'templates_count': max(0, int(count))}

    def _has_queued_or_running_jobs(self) -> bool:
        with self._health_lock:
            jobs = self._health_snapshot['jobs']
            return jobs['running'] > 0 or jobs['queued'] > 0

    def _invalidate_engine(self) -> None:
        with self._schema_lock:
            self._engine_invalidated = True
            self._engine_generation += 1
            self._schema_cache.clear()
            self._schema_cache_bytes = 0
        with self._health_lock:
            self._health_snapshot = {**self._health_snapshot, 'ntopcl_version': 'unavailable'}

    def _require_pinned_identity(self, live_id: tuple | None) -> tuple[int, tuple]:
        with self._schema_lock:
            if self._closed.is_set():
                raise RuntimeError('runtime_closed')
            if self._engine_invalidated:
                raise RuntimeError('engine_replaced')
            pinned = self._pinned_engine_identity
            gen = self._engine_generation
        if pinned is None or gen < 1:
            raise EngineUnavailable('engine_unavailable')
        if live_id is None or live_id != pinned:
            self._invalidate_engine()
            raise RuntimeError('engine_replaced')
        return gen, pinned

    @contextmanager
    def _pinned_engine_context(self):
        with self._schema_lock:
            if self._closed.is_set():
                raise RuntimeError('runtime_closed')
            if self._engine_invalidated:
                raise RuntimeError('engine_replaced')
            pinned = self._pinned_engine_identity
            gen = self._engine_generation
        if pinned is None or gen < 1:
            raise EngineUnavailable('engine_unavailable')
        try:
            with _pin_engine_files(self.ntopcl_exe, self._extra_arg_specs) as (live_id, pinned_argv):
                if live_id != pinned:
                    self._invalidate_engine()
                    raise RuntimeError('engine_replaced')
                yield gen, pinned, pinned_argv
        except _EngineIdentityError:
            self._invalidate_engine()
            raise RuntimeError('engine_replaced') from None

    def _recheck_pinned_engine(self, expected_gen: int, expected_id: tuple) -> None:
        live_id = _probe_engine_identity(self.ntopcl_exe, self._extra_arg_specs)
        gen, pinned = self._require_pinned_identity(live_id)
        if gen != expected_gen or pinned != expected_id:
            self._invalidate_engine()
            raise RuntimeError('engine_replaced')

    def _verify_engine_identity(self, *, allow_warmup: bool = True, cancel=None) -> tuple[int, tuple]:
        with self._schema_lock:
            if self._closed.is_set():
                raise RuntimeError('runtime_closed')
            if self._engine_invalidated:
                raise RuntimeError('engine_replaced')
            pinned = self._pinned_engine_identity
            gen = self._engine_generation
        if pinned is not None and gen >= 1:
            live_id = _probe_engine_identity(self.ntopcl_exe, self._extra_arg_specs)
            if live_id is None or live_id != pinned:
                self._invalidate_engine()
                raise RuntimeError('engine_replaced')
            return gen, pinned
        if not allow_warmup:
            raise EngineUnavailable('engine_unavailable')
        if self._has_queued_or_running_jobs():
            raise SchemaBusy('busy')
        status = self._warmup_engine_version(initial=False, cancel=cancel)
        if status == 'busy':
            raise SchemaBusy('busy')
        if status != 'ok':
            raise EngineUnavailable('engine_unavailable')
        with self._schema_lock:
            if self._engine_invalidated or self._pinned_engine_identity is None or self._engine_generation < 1:
                raise EngineUnavailable('engine_unavailable')
            return self._engine_generation, self._pinned_engine_identity

    def _lookup_schema_cache(self, name: str, cache_key: tuple) -> dict[str, Any] | None:
        with self._schema_lock:
            if self._closed.is_set() or self._engine_invalidated:
                return None
            entry = self._schema_cache.get(name)
            if entry is None:
                return None
            stored_key, encoded = entry
            if stored_key != cache_key:
                self._schema_cache.pop(name, None)
                self._schema_cache_bytes -= len(encoded)
                return None
            self._schema_cache.move_to_end(name)
        return json.loads(encoded)

    def _store_schema_cache(self, name: str, cache_key: tuple, encoded: bytes, *, expected_generation: int) -> bool:
        if len(encoded) > _SCHEMA_CACHE_MAX_BYTES:
            return True
        with self._schema_lock:
            if self._closed.is_set() or self._engine_invalidated or self._engine_generation != expected_generation:
                return False
            old = self._schema_cache.pop(name, None)
            if old is not None:
                self._schema_cache_bytes -= len(old[1])
            self._schema_cache[name] = (cache_key, encoded)
            self._schema_cache_bytes += len(encoded)
            while (len(self._schema_cache) > _SCHEMA_CACHE_MAX_ENTRIES
                   or self._schema_cache_bytes > _SCHEMA_CACHE_MAX_BYTES):
                _, (_, evicted) = self._schema_cache.popitem(last=False)
                self._schema_cache_bytes -= len(evicted)
            return True

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            for rec in self._jobs.values():
                try:
                    self._cancel_locked(rec)
                except OSError:
                    continue
            self._sync_health_locked()
        self._queue.put(None)
        self._worker.join(timeout=15)
        deadline = time.monotonic() + 15.0
        with self._probes_cv:
            while self._active_probes > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._probes_cv.wait(timeout=remaining)
            self._schema_cache.clear()
            self._schema_cache_bytes = 0

    def check_token(self, auth_header: str | None) -> bool:
        if not auth_header or not auth_header.startswith('Bearer '):
            return False
        provided = auth_header[7:].strip()
        return provided.isascii() and hmac.compare_digest(provided, self.token)

    def ntopcl_version(self, cancel=None) -> str:
        with self._health_lock:
            return str(self._health_snapshot['ntopcl_version'])

    def health(self, cancel=None, *, authenticated: bool = False) -> dict[str, Any]:
        if authenticated and not self._closed.is_set():
            should_recover = False
            with self._schema_lock:
                if (
                    self._engine_generation == 0
                    and not self._engine_invalidated
                    and not self._closed.is_set()
                    and time.monotonic() >= self._next_warmup_at
                ):
                    should_recover = True
            if should_recover:
                self._warmup_engine_version(initial=False, cancel=cancel)
        with self._health_lock:
            snap = self._health_snapshot
            jobs = dict(snap['jobs'])
            version = snap['ntopcl_version']
            templates_count = snap['templates_count']
            busy = snap['busy']
            queue_depth = snap['queue_depth']
        return {
            'protocol': PROTOCOL_VERSION,
            'status': 'ok',
            'capabilities': ['request_lookup_v1'],
            'time_utc': _utc_now(),
            'ntopcl_version': version,
            'templates_count': templates_count,
            'busy': busy,
            'queue_depth': queue_depth,
            'jobs': jobs,
        }

    def inspect_template_schema(self, template_name: str, *, cancel=None) -> dict[str, Any]:
        def _cancelled() -> bool:
            return self._closed.is_set() or (bool(cancel()) if cancel else False)

        if self._closed.is_set():
            raise RuntimeError('runtime_closed')
        with self._probes_cv:
            if self._closed.is_set():
                raise RuntimeError('runtime_closed')
            self._active_probes += 1
        try:
            tpl_path = _resolve_template(self.templates_dir, template_name)
            stat4, nbytes, _, digest = _stable_template_identity(tpl_path)
            gen, eng_id = self._verify_engine_identity(cancel=_cancelled)
            cache_key = (gen, eng_id, str(tpl_path), tpl_path.name, stat4, digest)
            cached = self._lookup_schema_cache(tpl_path.name, cache_key)
            if cached is not None:
                return cached
            if self._has_queued_or_running_jobs():
                raise SchemaBusy('busy')
            if not self._ntop_lock.acquire(blocking=False):
                cached = self._lookup_schema_cache(tpl_path.name, cache_key)
                if cached is not None:
                    return cached
                raise SchemaBusy('busy')
            self._set_engine_busy(True)
            try:
                cached = self._lookup_schema_cache(tpl_path.name, cache_key)
                if cached is not None:
                    return cached
                if self._has_queued_or_running_jobs():
                    raise SchemaBusy('busy')
                checkpoint(_cancelled)
                with self._pinned_engine_context() as (cur_gen, cur_eng_id, pinned_argv):
                    if cur_gen != gen or cur_eng_id != eng_id:
                        raise RuntimeError('engine_replaced')
                    result = inspect_schema(
                        pinned_argv,
                        tpl_path,
                        self.work_dir,
                        expected_sha256=digest,
                        expected_bytes=nbytes,
                        cancel=_cancelled,
                    )
                    checkpoint(_cancelled)
                    post_stat4, post_bytes, _, post_digest = _stable_template_identity(tpl_path)
                    if post_stat4 != stat4 or post_bytes != nbytes or post_digest != digest:
                        raise ValueError('template_mismatch')
                    self._recheck_pinned_engine(gen, eng_id)
                if result.get('exit_code') != 0:
                    return result
                if (
                    result.get('protocol') != PROTOCOL_VERSION
                    or result.get('template') != tpl_path.name
                    or result.get('template_sha256') != digest
                    or not _valid_schema_payload(result)
                ):
                    raise RuntimeError('output_invalid')
                encoded = json.dumps(result, ensure_ascii=False, allow_nan=False).encode('utf-8')
                if not self._store_schema_cache(tpl_path.name, cache_key, encoded, expected_generation=gen):
                    raise RuntimeError('engine_replaced')
                return json.loads(encoded)
            finally:
                self._set_engine_busy(False)
                self._ntop_lock.release()
        finally:
            with self._probes_cv:
                self._active_probes -= 1
                self._probes_cv.notify_all()

    def _request_path(self, request_id):
        if str(uuid.UUID(request_id, version=4)) != request_id:
            raise ValueError('Invalid request id')
        return self.work_dir / f'request-{request_id}.json'

    def _persist(self, rec, *, create=False):
        if not rec.request_id:
            return
        path = self._request_path(rec.request_id)
        row = {
            'request_id': rec.request_id, 'manifest_digest': rec.manifest_digest,
            'job_id': rec.job_id, 'template': rec.template, 'template_sha256': rec.template_sha256,
            'save_notebook': rec.save_notebook, 'state': rec.state, 'created_utc': rec.created_utc,
            'started_utc': rec.started_utc, 'finished_utc': rec.finished_utc, 'exit_code': rec.exit_code,
            'cancel_requested': rec.cancel_requested, 'output_files': rec.output_files,
        }
        tmp = path.with_suffix(f'.{uuid.uuid4().hex}.tmp')
        with tmp.open('x', encoding='utf-8') as stream:
            json.dump(row, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            try:
                os.link(tmp, path)
            except FileExistsError:
                raise RequestConflict('request_conflict') from None
            finally:
                tmp.unlink()
        else:
            os.replace(tmp, path)

    @staticmethod
    def _reload_output(rec):
        entry = next(
            (m for m in rec.output_files if isinstance(m, dict) and m.get('name') == 'output.json'), None,
        )
        rec._retry_output = False
        if (entry is None or type(entry.get('bytes')) is not int or not 0 < entry['bytes'] <= (1 << 20)
                or not _is_sha256_hex(entry.get('sha256'))):
            return
        try:
            with _open_verified_output_file(
                rec.job_dir / 'outputs/output.json',
                expected_bytes=entry['bytes'],
                expected_sha256=entry['sha256'],
            ) as chunks:
                rec.output_json = read_json(b''.join(chunks))
        except OSError:
            rec._retry_output = True
        except ValueError:
            rec.output_json = None

    def _get_locked(self, job_id):
        rec = self._jobs.get(job_id)
        if rec is not None and rec._retry_output:
            self._reload_output(rec)
        return rec

    def _lookup_locked(self, request_id):
        path = self._request_path(request_id)
        if not path.is_file():
            return None
        row = _bounded_json(path)
        job_id = row['job_id']
        if job_id in self._jobs:
            return self._get_locked(job_id)
        if job_id and not _JOB_ID.fullmatch(job_id):
            raise ValueError('Invalid job id')
        rec = JobRecord(**row)
        if job_id:
            rec.job_dir = self.work_dir / f'job-{job_id}'
            if rec.state in ('queued', 'running'):
                rec.state = 'interrupted'
                self._persist(rec)
            if rec.state == 'completed':
                self._reload_output(rec)
            self._jobs[job_id] = rec
            self._order.append(job_id)
            self._sync_health_locked()
        return rec

    def lookup_request(self, request_id, *, cancel=False):
        with self._lock:
            rec = self._lookup_locked(request_id)
            if cancel:
                if rec is None:
                    rec = JobRecord('', '', False, state='cancelled', request_id=request_id,
                                    cancel_requested=True, finished_utc=_utc_now())
                    self._persist(rec, create=True)
                else:
                    self._cancel_locked(rec)
            return rec

    def _cancel_locked(self, rec):
        if rec.state in ('queued', 'running'):
            rec.cancel_requested = True
            if rec.state == 'queued':
                rec.state = 'cancelled'
                rec.finished_utc = _utc_now()
                rec.error = 'Cancelled before execution'
            try:
                self._persist(rec)
            finally:
                self._sync_health_locked()
        return rec

    def _register(self, rec):
        with self._lock:
            if rec.request_id:
                previous = self._lookup_locked(rec.request_id)
                if previous is not None:
                    if previous.manifest_digest != rec.manifest_digest:
                        raise RequestConflict('request_conflict')
                    return previous
            with self._schema_lock:
                if (
                    self._closed.is_set()
                    or self._engine_invalidated
                    or self._pinned_engine_identity is None
                    or self._engine_generation < 1
                ):
                    raise EngineUnavailable('engine_unavailable')
            if rec.request_id:
                self._persist(rec, create=True)
            self._jobs[rec.job_id] = rec
            self._order.append(rec.job_id)
            self._prune_old_jobs_locked()
            self._sync_health_locked()
            self._queue.put(rec.job_id)
            return rec

    def submit_job(
        self,
        *,
        template_name: str,
        inputs_payload: dict[str, Any],
        bundle_zip_bytes,
        save_notebook: bool = False,
        build_artifact: bool = True,
        expected_template_sha256: str = '',
        request_id: str = '',
        stage: str = '',
    ) -> JobRecord:
        if request_id:
            self._request_path(request_id)
        tpl_path = _resolve_template(self.templates_dir, template_name)
        if expected_template_sha256 and not _is_sha256_hex(expected_template_sha256.lower()):
            raise ValueError(f'Invalid expected_template_sha256: {expected_template_sha256!r}')
        job_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
        job_dir = (self.work_dir / f'job-{job_id}').resolve()
        input_dir = job_dir / 'inputs'
        output_dir = job_dir / 'outputs'
        input_dir.mkdir(parents=True, exist_ok=False)
        output_dir.mkdir(parents=True, exist_ok=False)

        try:
            # Snapshot the exact template bytes at submission time and bind its digest.
            snapshot_path = job_dir / 'template_snapshot.ntop'
            tpl_sha = snapshot_template(tpl_path, snapshot_path)
            if expected_template_sha256 and not hmac.compare_digest(tpl_sha, expected_template_sha256.lower()):
                raise ValueError(
                    f'Template {template_name!r} sha256 {tpl_sha} does not match expected {expected_template_sha256}'
                )
            if bundle_zip_bytes:
                _extract_zip_safely(
                    bundle_zip_bytes,
                    input_dir,
                    max_uncompressed_bytes=self.max_upload_bytes * 2,
                )
            manifest = [m for m in collect_manifest(input_dir) if m['name'] != '_bridge_inputs.json']
            if stage in VOLUME_ORDER:
                names = {m['name'] for m in manifest}
                if (names not in (set(_V2_BASE_NAMES) | {'job_probes.csv'}, set(_V2_IMPLICIT_NAMES) | {'job_probes.csv'})
                        or not request_id or not save_notebook or not expected_template_sha256 or build_artifact):
                    raise ValueError('Invalid notebook submission')
            rendered_inputs = _render_inputs_payload(
                inputs_payload,
                input_dir=input_dir,
                output_dir=output_dir,
                job_dir=job_dir,
            )
            (job_dir / 'input.json').write_text(
                json.dumps(rendered_inputs, ensure_ascii=False, indent=2) + '\n',
                encoding='utf-8',
            )
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise

        record = JobRecord(
            job_id=job_id,
            template=template_name,
            template_sha256=tpl_sha,
            save_notebook=bool(save_notebook),
            job_dir=job_dir,
            build_artifact=bool(build_artifact),
            request_id=request_id,
            manifest_digest=request_digest(manifest, inputs_payload, stage, template_name, tpl_sha,
                                           save_notebook, build_artifact) if request_id else '',
        )
        try:
            result = self._register(record)
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        if result is not record:
            shutil.rmtree(job_dir, ignore_errors=True)
        return result

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._get_locked(job_id)

    def cancel_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            rec = self._get_locked(job_id)
            if rec is None:
                return None
            return self._cancel_locked(rec)

    def _prune_old_jobs_locked(self) -> None:
        finished = [
            jid
            for jid in self._order
            if jid in self._jobs and self._jobs[jid].state in ('completed', 'failed', 'cancelled')
        ]
        while len(finished) > self.keep_jobs:
            old_id = finished.pop(0)
            old = self._jobs.pop(old_id, None)
            if old_id in self._order:
                self._order.remove(old_id)
            if old is not None:
                shutil.rmtree(old.job_dir, ignore_errors=True)

    def _run_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            if job_id is None:
                return
            try:
                self._execute_job(job_id)
            except OSError:
                # A durable submission still blocks replay if the terminal write fails.
                continue

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None or rec.cancel_requested or rec.state != 'queued':
                self._sync_health_locked()
                return
            rec.state = 'running'
            rec.started_utc = _utc_now()
            try:
                self._persist(rec)
            except OSError:
                rec.state = 'failed'
                rec.error = 'persistence_failed'
                self._sync_health_locked()
                return
            self._sync_health_locked()

        job_dir = rec.job_dir
        output_dir = job_dir / 'outputs'
        output_json_path = output_dir / 'output.json'
        try:
            def cancelled():
                return rec.cancel_requested or self._closed.is_set()

            with license_slot(self._ntop_lock, cancelled):
                self._set_engine_busy(True)
                try:
                    with self._pinned_engine_context() as (exec_gen, exec_id, pinned_argv):
                        def _verify_live():
                            self._recheck_pinned_engine(exec_gen, exec_id)

                        exit_code, out, err = execute_notebook(
                            pinned_argv,
                            job_dir,
                            rec.template,
                            rec.template_sha256,
                            save_notebook=rec.save_notebook,
                            timeout_s=self.timeout_s,
                            cancel=cancelled,
                            before_launch=_verify_live,
                            after_launch=_verify_live,
                        )
                finally:
                    self._set_engine_busy(False)
            log_text = '' if rec.request_id else (out + err).decode('utf-8', 'replace').replace(self.token, '[redacted]')
            if not rec.request_id:
                with (output_dir / 'ntopcl.log').open('x', encoding='utf-8') as log:
                    log.write(log_text)
            artifact_path: Path | None = None
            artifact_bytes = 0
            artifact_sha256 = ''
            if rec.cancel_requested:
                parsed_out = None
                out_files = []
            elif exit_code == 0:
                out_files = collect_manifest(output_dir)
                oj_entry = next((m for m in out_files if m.get('name') == 'output.json'), None)
                if oj_entry is not None:
                    if type(oj_entry['bytes']) is not int or not 0 < oj_entry['bytes'] <= (1 << 20):
                        raise ValueError('output_invalid')
                    with _open_verified_output_file(
                        output_json_path,
                        expected_bytes=oj_entry['bytes'],
                        expected_sha256=oj_entry['sha256'],
                    ) as chunks:
                        parsed_out = read_json(b''.join(chunks))
                else:
                    parsed_out = None
                if rec.build_artifact and out_files:
                    zip_raw = _zip_verified_manifest(output_dir, out_files)
                    artifact_path = job_dir / 'artifact.zip'
                    artifact_path.write_bytes(zip_raw)
                    artifact_bytes = len(zip_raw)
                    artifact_sha256 = hashlib.sha256(zip_raw).hexdigest()
            else:
                parsed_out = None
                all_files = collect_manifest(output_dir)
                out_files = [] if rec.request_id else [m for m in all_files if m['name'] == 'ntopcl.log']
                if rec.build_artifact and out_files:
                    zip_raw = _zip_verified_manifest(output_dir, out_files)
                    artifact_path = job_dir / 'artifact.zip'
                    artifact_path.write_bytes(zip_raw)
                    artifact_bytes = len(zip_raw)
                    artifact_sha256 = hashlib.sha256(zip_raw).hexdigest()

            with self._lock:
                rec.exit_code = exit_code
                rec.log_tail = log_text[-8000:]
                rec.finished_utc = _utc_now()
                if rec.cancel_requested:
                    rec.state = 'cancelled'
                    rec.error = 'Cancelled during execution'
                    rec.output_files = []
                    rec.output_json = None
                    rec.artifact_zip = None
                    rec.artifact_bytes = 0
                    rec.artifact_sha256 = ''
                elif exit_code == 0:
                    rec.state = 'completed'
                    rec.output_files = out_files
                    rec.output_json = parsed_out
                    rec.artifact_zip = artifact_path
                    rec.artifact_bytes = artifact_bytes
                    rec.artifact_sha256 = artifact_sha256
                else:
                    rec.state = 'failed'
                    rec.error = f'nTopCL exited with code {exit_code}'
                    rec.output_files = out_files
                    rec.output_json = None
                    rec.artifact_zip = artifact_path
                    rec.artifact_bytes = artifact_bytes
                    rec.artifact_sha256 = artifact_sha256
                try:
                    self._persist(rec)
                finally:
                    self._prune_old_jobs_locked()
                    self._sync_health_locked()
        except Exception as exc:
            with self._lock:
                rec.state = 'cancelled' if isinstance(exc, Cancelled) else 'failed'
                rec.error = 'build_timeout' if isinstance(exc, TimeoutError) else rec.state
                rec.finished_utc = _utc_now()
                try:
                    self._persist(rec)
                finally:
                    self._prune_old_jobs_locked()
                    self._sync_health_locked()


class _BridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A disconnected client cannot receive an error. Never print request data.
        sys.stderr.write('Bridge request failed.\n')

    def __init__(self, server_address: tuple[str, int], runtime: BridgeRuntime) -> None:
        self.runtime = runtime
        super().__init__(server_address, _BridgeHandler)


class _BridgeHandler(BaseHTTPRequestHandler):
    server: _BridgeHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _disconnected(self):
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def _send_json(self, status: int, payload: dict[str, Any], *, extra_headers: dict[str, str] | None = None) -> None:
        def encode(data):
            return (json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')

        body = encode(payload)
        if len(body) > MAX_STATUS_BYTES and 'job_id' in payload:
            if payload.get('output_json') is not None:
                # Exponent notation can expand beyond the status limit. Keep both file and value digests.
                payload = dict(payload, output_json=None,
                               output_json_canonical_sha256=_canonical_json_sha256(payload['output_json']))
                body = encode(payload)
            if len(body) > MAX_STATUS_BYTES:
                body = encode(dict(payload, log_tail=''))
            if len(body) > MAX_STATUS_BYTES:
                status = HTTPStatus.INTERNAL_SERVER_ERROR
                body = encode({'error': 'Job manifest exceeds status limit'})
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _require_auth(self) -> bool:
        if len(self.headers.get_all('Authorization', [])) != 1 or not self.server.runtime.check_token(self.headers.get('Authorization')):
            self._send_json(HTTPStatus.UNAUTHORIZED, {'error': 'Unauthorized'})
            return False
        return True

    def _read_body(self):
        raw_len = self.headers.get('Content-Length')
        if raw_len is None:
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {'error': 'Content-Length header is required'})
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {'error': 'Invalid Content-Length'})
            return None
        if length < 0 or length > self.server.runtime.max_upload_bytes:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {'error': f'Body exceeds limit ({self.server.runtime.max_upload_bytes} bytes)'},
            )
            return None
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length')) != 1:
            self._send_json(HTTPStatus.BAD_REQUEST, {'error': 'Invalid body framing'})
            return None
        body = tempfile.TemporaryFile(dir=self.server.runtime.work_dir)
        try:
            while length:
                chunk = self.rfile.read(min(length, 1 << 20))
                if not chunk:
                    raise ConnectionError('Incomplete body')
                length -= len(chunk)
                body.write(chunk)
            body.seek(0)
            return body
        except Exception:
            body.close()
            raise

    def _request(self, request_id, *, cancel=False):
        try:
            rec = self.server.runtime.lookup_request(request_id, cancel=cancel)
        except (ValueError, OSError):
            self._send_json(HTTPStatus.BAD_REQUEST, {'error': 'Invalid request'})
            return
        if rec is None:
            self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Unknown request'})
            return
        self._send_json(HTTPStatus.OK, rec.public_view())

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        segments = [unquote(seg) for seg in parts.path.strip('/').split('/') if seg]

        if segments == ['health']:
            auth_headers = self.headers.get_all('Authorization', [])
            is_auth = len(auth_headers) == 1 and self.server.runtime.check_token(auth_headers[0])
            self._send_json(
                HTTPStatus.OK,
                self.server.runtime.health(self._disconnected, authenticated=is_auth),
            )
            return

        if not self._require_auth():
            return

        if len(segments) == 3 and segments[:2] == ['v1', 'requests']:
            return self._request(segments[2])

        if segments == ['v1', 'templates']:
            rows = _list_templates(self.server.runtime.templates_dir)
            self.server.runtime.update_templates_count(len(rows))
            self._send_json(
                HTTPStatus.OK,
                {
                    'protocol': PROTOCOL_VERSION,
                    'templates': rows,
                },
            )
            return

        if len(segments) == 4 and segments[:2] == ['v1', 'templates'] and segments[3] == 'schema':
            try:
                schema = self.server.runtime.inspect_template_schema(segments[2], cancel=self._disconnected)
            except SchemaBusy:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {'protocol': PROTOCOL_VERSION, 'error': 'busy'},
                    extra_headers={'Retry-After': '1'},
                )
                return
            except EngineUnavailable:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {'protocol': PROTOCOL_VERSION, 'error': 'engine_unavailable'},
                )
                return
            except (ValueError, FileNotFoundError):
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Not found'})
                return
            except Exception:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {'error': 'Schema failed'})
                return
            self._send_json(HTTPStatus.OK, schema)
            return

        if len(segments) == 3 and segments[:2] == ['v1', 'jobs']:
            rec = self.server.runtime.get_job(segments[2])
            if rec is None:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Job not found'})
                return
            self._send_json(HTTPStatus.OK, rec.public_view())
            return

        if len(segments) == 5 and segments[:2] == ['v1', 'jobs'] and segments[3] == 'files':
            rec = self.server.runtime.get_job(segments[2])
            deliverable = _deliverable_manifest(rec) if rec is not None else []
            if rec is None or not deliverable:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Job outputs not available'})
                return
            filename = segments[4]
            if not _is_safe_filename(filename):
                self._send_json(HTTPStatus.BAD_REQUEST, {'error': 'Invalid output filename'})
                return
            member = next((m for m in deliverable if m.get('name') == filename), None)
            if member is None:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': f'Output file not found: {filename}'})
                return
            outputs_root = (rec.job_dir / 'outputs').resolve()
            candidate = outputs_root / filename
            headers_sent = False
            try:
                with _open_verified_output_file(
                    candidate,
                    expected_bytes=member['bytes'],
                    expected_sha256=member['sha256'],
                ) as chunks:
                    self.send_response(HTTPStatus.OK)
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Content-Length', str(member['bytes']))
                    self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{quote(candidate.name)}")
                    self.end_headers()
                    headers_sent = True
                    for chunk in chunks:
                        self.wfile.write(chunk)
            except (FileNotFoundError, ValueError, OSError):
                if headers_sent:
                    raise
                self._send_json(HTTPStatus.NOT_FOUND, {'error': f'Output file not available: {filename}'})
            return

        if len(segments) == 4 and segments[:2] == ['v1', 'jobs'] and segments[3] == 'artifact':
            rec = self.server.runtime.get_job(segments[2])
            deliverable = _deliverable_manifest(rec) if rec is not None else []
            if rec is None or not deliverable:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Artifact not available'})
                return
            if rec.artifact_zip is not None and rec.artifact_bytes > 0 and rec.artifact_sha256:
                headers_sent = False
                try:
                    with _open_verified_output_file(
                        rec.artifact_zip,
                        expected_bytes=rec.artifact_bytes,
                        expected_sha256=rec.artifact_sha256,
                    ) as chunks:
                        self.send_response(HTTPStatus.OK)
                        self.send_header('Content-Type', 'application/zip')
                        self.send_header('Content-Length', str(rec.artifact_bytes))
                        self.send_header('Content-Disposition', f'attachment; filename="job-{rec.job_id}.zip"')
                        self.end_headers()
                        headers_sent = True
                        for chunk in chunks:
                            self.wfile.write(chunk)
                    return
                except ValueError:
                    if headers_sent:
                        raise
                    # Existing prebuilt archive failed size/SHA-256 or ordinary-file verification.
                    self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Artifact not available'})
                    return
                except OSError:
                    if headers_sent:
                        raise
                    # Prebuilt cache missing or unreadable: fall back to manifest-verified rebuild below.
                    pass
            outputs_dir = rec.job_dir / 'outputs'
            try:
                data = _zip_verified_manifest(outputs_dir, deliverable)
            except (FileNotFoundError, ValueError, OSError):
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Artifact not available'})
                return
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', 'application/zip')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Content-Disposition', f'attachment; filename="job-{rec.job_id}.zip"')
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Unknown endpoint'})

    def do_POST(self) -> None:
        if not self._require_auth():
            return

        parts = urlsplit(self.path)
        segments = [unquote(seg) for seg in parts.path.strip('/').split('/') if seg]

        if len(segments) == 4 and segments[:2] == ['v1', 'requests'] and segments[3] == 'cancel':
            return self._request(segments[2], cancel=True)

        if len(segments) == 4 and segments[:2] == ['v1', 'jobs'] and segments[3] == 'cancel':
            rec = self.server.runtime.cancel_job(segments[2])
            if rec is None:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Job not found'})
                return
            self._send_json(HTTPStatus.OK, rec.public_view())
            return

        if segments == ['v1', 'jobs']:
            body = self._read_body()
            if body is None:
                return
            content_type = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            try:
                if content_type == 'application/zip':
                    template_name = unquote(self.headers.get('X-TM1-Template', '')).strip()
                    raw_inputs_header = self.headers.get('X-TM1-Inputs-JSON', '')
                    save_notebook = self.headers.get('X-TM1-Save-Notebook', 'false').lower() == 'true'
                    build_artifact = self.headers.get('X-TM1-Build-Artifact', 'true').lower() != 'false'
                    expected_template_sha256 = self.headers.get('X-TM1-Expected-Template-SHA256', '').strip()
                    inputs_payload = read_json(unquote(raw_inputs_header)) if raw_inputs_header else None
                    if inputs_payload is None:
                        with zipfile.ZipFile(body, 'r') as zf:
                            if '_bridge_inputs.json' in zf.namelist():
                                if zf.getinfo('_bridge_inputs.json').file_size > 1 << 20:
                                    raise ValueError('Inputs too large')
                                inputs_payload = read_json(zf.read('_bridge_inputs.json'))
                            else:
                                inputs_payload = {'inputs': []}
                    bundle_bytes = body
                else:
                    raw = body.read((1 << 20) + 1)
                    if len(raw) > 1 << 20:
                        raise ValueError('Body too large')
                    req = read_json(raw)
                    if not isinstance(req, dict):
                        raise ValueError('JSON body must be an object')
                    template_name = str(req.get('template', '')).strip()
                    inputs_payload = req.get('inputs', {'inputs': []})
                    save_notebook = bool(req.get('save_notebook', False))
                    build_artifact = bool(req.get('build_artifact', True))
                    expected_template_sha256 = str(req.get('expected_template_sha256', '')).strip()
                    bundle_bytes = None

                rec = self.server.runtime.submit_job(
                    template_name=template_name,
                    inputs_payload=inputs_payload,
                    bundle_zip_bytes=bundle_bytes,
                    save_notebook=save_notebook,
                    build_artifact=build_artifact,
                    expected_template_sha256=expected_template_sha256,
                    request_id=self.headers.get('X-TM1-Request-Id', ''),
                    stage=self.headers.get('X-TM1-Stage', ''),
                )
            except RequestConflict:
                self._send_json(HTTPStatus.CONFLICT, {'error': 'request_conflict'})
                return
            except EngineUnavailable:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {'protocol': PROTOCOL_VERSION, 'error': 'engine_unavailable'},
                )
                return
            except (ValueError, KeyError, TypeError, zipfile.BadZipFile, NotImplementedError):
                self._send_json(HTTPStatus.BAD_REQUEST, {'error': 'Invalid submission'})
                return
            except FileNotFoundError:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Not found'})
                return
            finally:
                body.close()
            self._send_json(HTTPStatus.ACCEPTED, rec.public_view())
            return

        self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Unknown endpoint'})


# ---------------------------------------------------------------------------
# Client helpers (used by CLI and reusable from Python workflows)
# ---------------------------------------------------------------------------

_TAILSCALE_NET = ipaddress.ip_network('100.64.0.0/10')


def _should_bypass_proxy(url: str) -> bool:
    host = (urlsplit(url).hostname or '').lower()
    if not host or host == 'localhost' or host.endswith(('.ts.net', '.local')):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.is_loopback or addr.is_private or addr.is_link_local:
        return True
    return isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_NET


def _tail_interface(host):
    """Check the Windows route and interface alias for an explicit IPv4 peer."""
    if sys.platform != 'win32' or ipaddress.ip_address(host) not in _TAILSCALE_NET:
        raise ValueError('untrusted_transport')
    api = ct.WinDLL('iphlpapi')
    index = ct.c_ulong()
    luid = ct.c_ulonglong()
    alias = ct.create_unicode_buffer(257)
    addr = int.from_bytes(socket.inet_aton(host), 'little')
    if (api.GetBestInterface(ct.c_ulong(addr), ct.byref(index)) or not index.value
            or api.ConvertInterfaceIndexToLuid(index, ct.byref(luid))
            or api.ConvertInterfaceLuidToAlias(ct.byref(luid), alias, len(alias))
            or alias.value.casefold() != 'tailscale'):
        raise ValueError('untrusted_transport')
    return index.value


def validate_origin(origin, *, allow_tailscale_http=False, loopback=False):
    if (not isinstance(origin, str) or not origin.isascii() or not origin
            or re.search(r'[\x00-\x20\x7f\\@?#%*]', origin)):
        raise ValueError('untrusted_transport')
    parts = urlsplit(origin)
    host = parts.hostname
    if (not host or not re.fullmatch(r'[A-Za-z0-9.:_-]+', host) or parts.path not in ('', '/')
            or parts.netloc.endswith(':') or parts.port == 0 or parts.scheme not in ('https', 'http')):
        raise ValueError('untrusted_transport')
    if parts.scheme == 'http' and not (loopback and host in ('127.0.0.1', '::1')):
        if allow_tailscale_http is not True or ipaddress.ip_address(host) not in _TAILSCALE_NET:
            raise ValueError('untrusted_transport')
        _tail_interface(host)
    return origin.rstrip('/')


def _check_token(token):
    if not isinstance(token, str) or not re.fullmatch(r'[\x21-\x7e]{8,4096}', token):
        raise ValueError('credential_required')


class _DirectHTTP(http.client.HTTPConnection):
    def connect(self):
        if self.host in ('127.0.0.1', '::1'):
            super().connect()
            return
        index = _tail_interface(self.host)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        # Pin the Windows IP_UNICAST_IF in network byte order before TCP connect.
        self.sock.setsockopt(socket.IPPROTO_IP, 31, index.to_bytes(4, 'big'))
        self.sock.connect((self.host, self.port))
        if (self.sock.getpeername() != (self.host, self.port)
                or ipaddress.ip_address(self.sock.getsockname()[0]) not in _TAILSCALE_NET
                or _tail_interface(self.host) != index):
            self.close()
            raise ValueError('untrusted_transport')


class _DirectHTTPS(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        peers = {ipaddress.ip_address(row[4][0]) for row in addresses}
        if not peers or any(not (ip.is_private or ip in _TAILSCALE_NET)
                            or ip.is_unspecified or ip.is_multicast or ip.is_link_local for ip in peers):
            raise ValueError('untrusted_transport')
        # Keep the host for SNI and certificate verification. Connect to the checked IP.
        self._create_connection = lambda address, timeout, source_address: socket.create_connection(
            (addresses[0][4][0], self.port), timeout, source_address)
        super().connect()
        if ipaddress.ip_address(self.sock.getpeername()[0]) not in peers:
            self.close()
            raise ValueError('untrusted_transport')


class _NoRedirect(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()
        raise ValueError('untrusted_transport')

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class _DirectHandler(HTTPHandler, HTTPSHandler):
    def __init__(self, connections, cancel):
        self.cancel = cancel
        super().__init__()
        self.connections = connections

    def _open(self, request, cls):
        def create(*args, **kwargs):
            if cls is _DirectHTTPS:
                kwargs['context'] = ssl.create_default_context()
            conn = cls(*args, **kwargs)
            connect = conn.connect

            def checked_connect():
                connect()
                conn.live_socket = conn.sock
                checkpoint(self.cancel)
            conn.connect = checked_connect
            self.connections.append(conn)
            return conn
        return self.do_open(create, request)

    def http_open(self, request):
        return self._open(request, _DirectHTTP)

    def https_open(self, request):
        return self._open(request, _DirectHTTPS)


@contextmanager
def _response(url, *, token='', method='GET', headers=None, data=None, timeout_s=60,
              allow_tailscale_http=False, cancel=None):
    checkpoint(cancel)
    parts = urlsplit(url)
    if parts.fragment or parts.query or re.search(r'[\x00-\x20\x7f\\]', url):
        raise ValueError('untrusted_transport')
    validate_origin(f'{parts.scheme}://{parts.netloc}', allow_tailscale_http=allow_tailscale_http, loopback=True)
    request = Request(url, data=data, headers=headers or {}, method=method)
    if token:
        _check_token(token)
        request.add_unredirected_header('Authorization', f'Bearer {token}')
    connections = []
    opener = build_opener(ProxyHandler({}), _NoRedirect(), _DirectHandler(connections, cancel))
    stop = threading.Event()
    deadline = time.monotonic() + timeout_s

    def interrupt():
        while not stop.wait(0.05):
            if time.monotonic() >= deadline or cancel and cancel():
                for conn in connections:
                    if getattr(conn, 'live_socket', None):
                        try:
                            conn.live_socket.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                break

    monitor = threading.Thread(target=interrupt, daemon=True)
    monitor.start()
    try:
        try:
            response = opener.open(request, timeout=timeout_s)
        except HTTPError as exc:
            response = exc
        with response:
            yield response
    except (URLError, OSError, http.client.HTTPException):
        checkpoint(cancel)
        raise RuntimeError('remote_unreachable') from None
    finally:
        stop.set()
        monitor.join()
        for conn in connections:
            conn.close()


def _http_request(url, *, limit=MAX_STATUS_BYTES, **options):
    with _response(url, **options) as resp:
        if resp.status >= 300:
            return resp.status, b''
        data = resp.read(limit + 1)
        checkpoint(options.get('cancel'))
        if len(data) > limit:
            raise ValueError('Oversized response')
        return resp.status, data


def remote_json(origin, path, *, token, allow_tailscale_http=False, **options):
    base = validate_origin(origin, allow_tailscale_http=allow_tailscale_http)
    _check_token(token)
    status, data = _http_request(base + path, token=token, allow_tailscale_http=allow_tailscale_http, **options)
    if status in (401, 403):
        raise ValueError('credential_required')
    if status == 409:
        raise ValueError('request_conflict')
    if status == 503 and path.startswith('/v1/templates/') and path.endswith('/schema'):
        raise ValueError('engine_unavailable')
    if status not in (200, 202):
        raise RuntimeError('remote_unreachable')
    obj = read_json(data)
    if not isinstance(obj, dict) or obj.get('protocol') != PROTOCOL_VERSION:
        raise ValueError('output_invalid')
    _restore_split_output(base, obj, token=token, allow_tailscale_http=allow_tailscale_http,
                          timeout_s=options.get('timeout_s', 60), cancel=options.get('cancel'))
    return obj


def remote_submit(origin, *, template, template_sha256, request_id, stage, archive, **options):
    if (not _is_safe_filename(template, suffix='.ntop') or not _is_sha256_hex(template_sha256)
            or str(uuid.UUID(request_id, version=4)) != request_id or stage not in VOLUME_ORDER):
        raise ValueError('Invalid submission')
    size = archive.seek(0, 2)
    if not 0 < size <= DEFAULT_MAX_UPLOAD_BYTES:
        raise ValueError('capacity')
    _assert_archive_delivery_eligible(archive)
    archive.seek(0)
    headers = {
        'Content-Type': 'application/zip', 'Content-Length': str(size), 'X-TM1-Stage': stage,
        'X-TM1-Template': quote(template, safe=''), 'X-TM1-Expected-Template-SHA256': template_sha256,
        'X-TM1-Save-Notebook': 'true', 'X-TM1-Build-Artifact': 'false', 'X-TM1-Request-Id': request_id,
    }
    return remote_json(origin, '/v1/jobs', method='POST', headers=headers, data=archive, **options)


def _job_path(job_id):
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError('Invalid job id')
    return f'/v1/jobs/{job_id}'


def remote_status(origin, job_id, **options):
    return remote_json(origin, _job_path(job_id), **options)


def remote_cancel(origin, job_id, **options):
    return remote_json(origin, _job_path(job_id) + '/cancel', method='POST', **options)


def remote_lookup(origin, request_id, *, revoke=False, **options):
    if str(uuid.UUID(request_id, version=4)) != request_id:
        raise ValueError('Invalid request id')
    path = f'/v1/requests/{request_id}'
    return remote_json(origin, path + '/cancel', method='POST', **options) if revoke else remote_json(origin, path, **options)


def fetch_verified_file(origin, job_id, member, dest_path, *, token, max_bytes, allow_tailscale_http=False,
                        cancel=None, timeout_s=120):
    """Write a fresh private file. A partial file is never a verified result."""
    base = validate_origin(origin, allow_tailscale_http=allow_tailscale_http)
    _check_token(token)
    name, size, expected = member['name'], member['bytes'], member['sha256']
    if (not _is_safe_filename(name) or type(size) is not int or not 0 < size <= max_bytes
            or not _is_sha256_hex(expected)):
        raise ValueError('output_invalid')
    url = base + _job_path(job_id) + '/files/' + quote(name, safe='')
    with _response(url, token=token, timeout_s=timeout_s, cancel=cancel,
                   allow_tailscale_http=allow_tailscale_http) as response:
        if (response.status != 200 or response.headers.get_all('Content-Length') != [str(size)]
                or response.getheader('Transfer-Encoding') or response.getheader('Content-Encoding')):
            raise ValueError('download_pending')
        digest = hashlib.sha256()
        total = 0
        with dest_path.open('xb') as dst:
            while True:
                checkpoint(cancel)
                chunk = response.read1(min(size - total + 1, 1 << 18))
                if not chunk:
                    break
                total += len(chunk)
                if total > size:
                    raise ValueError('download_pending')
                dst.write(chunk)
                digest.update(chunk)
        if total != size or digest.hexdigest() != expected:
            raise ValueError('download_pending')
    return dest_path


def _assert_remote_delivery_eligible(verified: dict[str, Any]) -> None:
    """Require positive qualification on both copies of an adjoint certificate."""
    docs = verified['mapping'], verified['provenance']
    message = 'Remote delivery denied: research or unqualified adjoint bundle'
    adjoint = 'optimization_adjoint_v1'

    def check_flags(doc):
        if not isinstance(doc, dict):
            raise ValueError(message)
        states = doc.get('states', {})
        design = doc.get('design', {})
        if (doc.get('watermark') not in (None, '') or doc.get('research_handoff') or 'disclaimer_zh' in doc
                or not isinstance(states, dict) or not isinstance(design, dict)
                or ('states' in doc and (states.get('handoff') != 'ready' or states.get('design') != 'eligible'))
                or ('design' in doc and design.get('eligible') is not True)
                or doc.get('calibration_verified', True) is not True):
            raise ValueError(message)
        if 'design_by_role' in doc:
            roles = doc['design_by_role']
            if not isinstance(roles, dict) or not roles:
                raise ValueError(message)
            for gate in roles.values():
                if (not isinstance(gate, dict) or gate.get('status') != 'eligible'
                        or gate.get('eligible') is not True or gate.get('reasons') != []):
                    raise ValueError(message)

    def has_adjoint_marker(doc):
        source = doc.get('source')
        return (doc.get('source_format') == adjoint or 'certification' in doc or 'design_by_role' in doc
                or (isinstance(source, dict) and (
                    source.get('source_kind') == 'adjoint' or source.get('role') in ('baseline', 'candidate')
                )))

    for doc in docs:
        check_flags(doc)
    if not any(has_adjoint_marker(doc) for doc in docs):
        return
    cert = docs[0].get('certification')
    check_flags(cert)
    states = cert.get('states', {})
    design = cert.get('design', {})
    roles = cert.get('design_by_role', {})
    required = dict(recompute='passed', comparison='improved', physical='passed', design='eligible', handoff='ready')
    if (cert.get('calibration_verified') is not True or cert.get('handoff_if_qc_passes') != 'ready'
            or any(states.get(k) != v for k, v in required.items()) or states.get('qc') not in ('pass', 'warn')
            or cert.get('watermark', '') is not None or not isinstance(roles, dict)):
        raise ValueError(message)
    for gate in (design, roles.get('baseline'), roles.get('candidate')):
        if (not isinstance(gate, dict) or gate.get('status') != 'eligible'
                or gate.get('eligible') is not True or gate.get('reasons') != []):
            raise ValueError(message)
    if 'comparison' in cert and (not isinstance(cert['comparison'], dict)
                                 or cert['comparison'].get('status') != 'improved'):
        raise ValueError(message)
    for key, status in (('physical', 'passed'), ('calibration', 'measured')):
        if key in cert:
            evidence = cert[key]
            for role in ('baseline', 'candidate'):
                row = evidence.get(role) if isinstance(evidence, dict) else None
                if (not isinstance(row, dict) or row.get('status') != status
                        or key == 'physical' and row.get('passed') is not True):
                    raise ValueError(message)
    terms = dict(source_format=adjoint, certification=cert, states=states, design=design,
                 design_by_role=roles, watermark=None)
    for doc in docs:
        if any(k not in doc or _canonical_json_sha256(doc[k]) != _canonical_json_sha256(v)
               for k, v in terms.items()):
            raise ValueError(message)


def _delivery_metadata(paths):
    """Check the exact metadata bytes that will enter the upload."""
    metadata = {}
    documents = {}
    for path in paths:
        key = {'ntop_mapping.json': 'mapping', 'provenance.json': 'provenance'}.get(path.name.casefold())
        if key:
            pair = documents.setdefault(path.parent, {})
            if key in pair or not _ordinary(path) or path.stat().st_size > DEFAULT_MAX_UPLOAD_BYTES:
                raise ValueError('Invalid upload metadata')
            raw = path.read_bytes()
            metadata[path] = raw
            pair[key] = read_json(raw)
    for pair in documents.values():
        if set(pair) != {'mapping', 'provenance'}:
            raise ValueError('Invalid upload metadata')
        _assert_remote_delivery_eligible(pair)
    return metadata


_ROUTE2_BUNDLE_FILES = frozenset({
    'phase_x.csv', 'phase_y.csv', 'phase_z.csv',
    'grad_phase_x.csv', 'grad_phase_y.csv', 'grad_phase_z.csv',
    'lfield.csv', 'tfield.csv', 'geometry.csv', 'controls.csv', 'ports.csv',
    'job_probes.csv', 'ntop_formula_zh.md',
    'ntop_mapping.json', 'provenance.json',
})
_ROUTE2_INPUT_MARKERS = frozenset({
    'phase_x_csv', 'phase_y_csv', 'phase_z_csv',
    'grad_phase_x_csv', 'grad_phase_y_csv', 'grad_phase_z_csv',
    'probe_in_csv', 'probe_out_csv', 'tfield_csv',
})


def _is_route2_submission(
    template: str,
    inputs_payload: dict[str, Any],
    payload: bytes,
    *,
    has_bundle_dir: bool,
) -> bool:
    names: set[str] = set()
    if isinstance(inputs_payload, dict) and isinstance(inputs_payload.get('inputs'), list):
        names = {
            str(entry.get('name'))
            for entry in inputs_payload['inputs']
            if isinstance(entry, dict) and isinstance(entry.get('name'), str)
        }
        if (names & _ROUTE2_INPUT_MARKERS) or any(names == expected for expected in _EXACT_INPUTS_BY_STAGE.values()):
            return True
    phase_templates = {
        name.casefold()
        for (stage, _), name in _STAGE_TEMPLATE_MAP.items()
        if stage != 'implicit'
    }
    if isinstance(template, str) and template.strip().casefold() in phase_templates and (has_bundle_dir or names):
        return True
    try:
        with zipfile.ZipFile(io.BytesIO(payload), 'r') as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                leaf = info.filename.replace('\\', '/').split('/')[-1].casefold()
                if leaf in _ROUTE2_BUNDLE_FILES:
                    return True
    except zipfile.BadZipFile:
        return True
    return False


def _assert_archive_delivery_eligible(archive) -> None:
    """Verify actual bundle metadata inside a ZIP archive before any remote submit."""
    pos = archive.tell()
    try:
        archive.seek(0)
        try:
            with zipfile.ZipFile(archive, 'r') as zf:
                documents: dict[str, dict[str, Any]] = {}
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    parts = info.filename.replace('\\', '/').split('/')
                    key = {'ntop_mapping.json': 'mapping', 'provenance.json': 'provenance'}.get(parts[-1].casefold())
                    if not key:
                        continue
                    parent = '/'.join(parts[:-1])
                    pair = documents.setdefault(parent, {})
                    if key in pair or info.file_size > DEFAULT_MAX_UPLOAD_BYTES:
                        raise ValueError('Invalid upload metadata')
                    with zf.open(info, 'r') as member:
                        raw = member.read(DEFAULT_MAX_UPLOAD_BYTES + 1)
                    if len(raw) > DEFAULT_MAX_UPLOAD_BYTES:
                        raise ValueError('Invalid upload metadata')
                    pair[key] = read_json(raw)
        except zipfile.BadZipFile as exc:
            raise ValueError('Invalid upload archive') from exc
        if not documents:
            raise ValueError('Remote delivery denied: missing bundle metadata')
        for pair in documents.values():
            if set(pair) != {'mapping', 'provenance'}:
                raise ValueError('Invalid upload metadata')
            _assert_remote_delivery_eligible(pair)
    finally:
        archive.seek(pos)


def pack_verified_upload(stream, directory, manifest, inputs, *, cancel=None):
    """Check and compress the same bytes in a single pass."""
    names = sorted(m['name'] for m in manifest)
    if (not _ordinary(directory, directory=True) or sorted(p.name for p in directory.iterdir()) != names
            or len(set(n.casefold() for n in names)) != len(names) or '_bridge_inputs.json' in names
            or any(not _is_safe_filename(name) for name in names)):
        raise ValueError('Upload directory contents changed since prepare')
    metadata = _delivery_metadata(directory / name for name in names)
    total = 0
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for member in sorted(manifest, key=lambda m: m['name']):
            path = directory / member['name']
            size = member['bytes']
            total += size
            if not _ordinary(path) or path.stat().st_size != size or total > DEFAULT_MAX_UPLOAD_BYTES * 2:
                raise ValueError('Upload size changed since prepare')
            digest = hashlib.sha256()
            with (io.BytesIO(metadata[path]) if path in metadata else path.open('rb')) as src, archive.open(path.name, 'w') as dst:
                remaining = size
                while True:
                    checkpoint(cancel)
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError('Upload size changed since prepare')
                    digest.update(chunk)
                    dst.write(chunk)
            if remaining or digest.hexdigest() != member['sha256']:
                raise ValueError('Upload digest changed since prepare')
        archive.writestr('_bridge_inputs.json', (json.dumps(inputs, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    if stream.tell() > DEFAULT_MAX_UPLOAD_BYTES:
        raise ValueError('capacity')


def _pack_bundle_with_inputs(
    bundle_dir: Path | None,
    inputs_payload: dict[str, Any],
    *,
    upload_manifest: list[dict[str, Any]] | None = None,
) -> bytes:
    buf = io.BytesIO()
    if upload_manifest is not None:
        if bundle_dir is None:
            raise ValueError('upload_manifest requires bundle_dir')
        pack_verified_upload(buf, bundle_dir, upload_manifest, inputs_payload)
        return buf.getvalue()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        if bundle_dir is not None:
            root = bundle_dir.resolve()
            if not root.is_dir():
                raise FileNotFoundError(f'Bundle directory not found: {root}')
            paths = [path for path in sorted(root.rglob('*')) if path.is_file()]
            metadata = _delivery_metadata(paths)
            for path in paths:
                name = path.relative_to(root).as_posix()
                if path in metadata:
                    archive.writestr(name, metadata[path])
                else:
                    archive.write(path, arcname=name)
        archive.writestr(
            '_bridge_inputs.json',
            (json.dumps(inputs_payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
        )
    return buf.getvalue()


def _required_outputs_for_stage(stage: str, template_name: str = '') -> list[str]:
    if stage == 'implicit':
        return ['CoreBody.stl']
    if stage == 'phase':
        return ['CoreBody.stl', 'probe_values.csv']
    if stage == 'shell':
        return ['FinalBody.stl', 'probe_values.csv']
    if stage in ('phase_ntop', 'shell_ntop'):
        out = ['probe_values.csv']
        if template_name:
            out.append(template_name)
        return out
    raise ValueError(f'Unsupported stage for required outputs: {stage!r}')


def _compute_shell_eta_mm(stage: str, mesh_tol_mm: float | None) -> float:
    if stage == 'shell_ntop':
        return 0.1
    if mesh_tol_mm is None:
        raise ValueError('shell stage requires positive mesh_tol_mm')
    return max(0.05, 2.0 * float(mesh_tol_mm))


def _extract_output_entries(out_json: Any) -> list[Any]:
    """Support both classic {'outputs': [...]} and native nTop 6.6.2 top-level [...] output.json."""
    if isinstance(out_json, list):
        if not out_json:
            raise RuntimeError('Remote job output.json must contain a non-empty outputs list')
        return out_json
    if isinstance(out_json, dict):
        outputs = out_json.get('outputs')
        if not isinstance(outputs, list) or len(outputs) == 0:
            raise RuntimeError('Remote job output.json must contain a non-empty outputs list')
        return outputs
    raise RuntimeError('Remote job completed without a parsed output.json object or list')


def _is_ntop_scalar_obj(val: Any) -> bool:
    return isinstance(val, dict) and 'val' in val and 'isFinite' in val


def _is_ntop_list_obj(val: Any) -> bool:
    return isinstance(val, dict) and 'value' in val and isinstance(val['value'], list) and 'version' in val


def _unwrap_ntop_number(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    if _is_ntop_scalar_obj(val) and val.get('isFinite') is True:
        raw = val.get('val')
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            fval = float(raw)
            return fval if math.isfinite(fval) else None
    return None


def _extract_ntop_volumes_mm3(entries: list[Any]) -> list[float] | None:
    """Extract numeric Volumes_mm3 list from native nTop 6.6.2 or plain output.json entries."""
    for item in entries:
        if not isinstance(item, dict):
            continue
        if item.get('name') != 'Volumes_mm3':
            continue
        raw_val = item.get('value')
        seq = raw_val.get('value') if _is_ntop_list_obj(raw_val) else raw_val
        if isinstance(seq, list) and seq:
            nums = [_unwrap_ntop_number(el) for el in seq]
            if all(v is not None for v in nums):
                return [float(v) for v in nums if v is not None]
    return None


VOLUME_ORDER = {
    'phase_ntop': ('Core', 'CoreFluidA', 'CoreFluidB'),
    'shell_ntop': ('Core', 'Final', 'FluidA', 'FluidB', 'Outer'),
}
MAX_CLOSURE = 0.005


class VolumeError(ValueError):
    def __init__(self, condition, **values):
        super().__init__(condition)
        self.details = dict(condition=condition, **values)


def _positive(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
        raise ValueError('Expected a positive finite number')
    return float(value)


def _strict_volumes(doc, stage):
    if isinstance(doc, dict):
        if set(doc) != {'outputs'}:
            raise ValueError('Unexpected output fields')
        doc = doc['outputs']
    if stage not in VOLUME_ORDER or not isinstance(doc, list) or len(doc) != 1 or not isinstance(doc[0], dict):
        raise ValueError('Expected exactly one volume output')
    item = doc[0]
    if (set(item) - {'name', 'type', 'value', 'components'} or item.get('name') != 'Volumes_mm3'
            or item.get('type') != 'list<real>'):
        raise ValueError('Invalid volume output contract')
    val = item.get('value')
    if (not isinstance(val, dict) or set(val) != {'dim', 'version', 'value'} or val['dim'] != {}
            or val['version'] != [1, 0, 0] or any(type(x) is not int for x in val['version'])
            or not isinstance(val['value'], list)):
        raise ValueError('Invalid volume list')
    count = len(VOLUME_ORDER[stage])
    if len(val['value']) != count:
        raise VolumeError('count', expected_count=count, actual_count=len(val['value']))
    numbers = []
    for scalar in val['value']:
        if (not isinstance(scalar, dict) or set(scalar) != {'val', 'isFinite', 'units'}
                or scalar['isFinite'] is not True or scalar['units'] != {}):
            raise ValueError('Invalid volume entry')
        number = scalar['val']
        if type(number) in (float, int) and math.isfinite(number) and number <= 0:
            raise VolumeError('non_positive', observed=float(number), limit=0)
        numbers.append(_positive(number))
    components = item.get('components', [])
    expected = [{'type': 'real', 'components': [], 'value': x} for x in val['value']]
    if components != [] and _canonical_json_sha256(components) != _canonical_json_sha256(expected):
        raise ValueError('Inconsistent volume components')
    return numbers


def validate_volumes(output_json, *, strict=False, stage='', domain_mm=None, t_shell_mm=None):
    """Check raw JSON before a strict audit. Preserve the low-level CLI output fields."""
    if isinstance(output_json, (str, bytes)):
        if len(output_json) > 1 << 20:
            raise ValueError('Output too large')
        output_json = read_json(output_json)
    if not strict:
        outputs = _extract_output_entries(output_json)
        for idx, item in enumerate(outputs):
            if not isinstance(item, dict) or not item or 'value' not in item:
                raise RuntimeError(f'Remote job output.json outputs[{idx}] is empty or missing value')
            _validate_output_json_value(item.get('value'), f'outputs[{idx}]', allow_zero_scalar=False)
        vols = _extract_ntop_volumes_mm3(outputs)
        if vols is None:
            return {}
        if any(v <= 0.0 for v in vols):
            raise RuntimeError('Remote job Volumes_mm3 contains non-positive value')
        result = {'volumes_mm3': vols}
        if len(vols) == 5:
            result['volume_closure_rel_err'] = abs(sum(vols[1:4]) - vols[4]) / max(vols[4], 1e-12)
        elif len(vols) == 3:
            result['volume_sum_mm3'] = sum(vols)
        return result

    vols = _strict_volumes(output_json, stage)
    if not isinstance(domain_mm, (list, tuple)) or len(domain_mm) != 3:
        raise ValueError('Invalid core domain')
    dims = [_positive(v) for v in domain_mm]
    core_box = _positive(math.prod(dims))
    result = {'volumes_mm3': vols, 'core_box_mm3': core_box}
    if stage == 'shell_ntop':
        s = _positive(t_shell_mm)
        expected_outer = _positive(math.prod(d + 2 * s for d in dims))
        outer_err = abs(vols[4] - expected_outer) / expected_outer
        if outer_err > MAX_CLOSURE:
            raise VolumeError('outer_box', observed=outer_err, limit=MAX_CLOSURE)
        if vols[0] > core_box:
            raise VolumeError('ordering', observed=vols[0], limit=core_box)
        if vols[1] < vols[0]:
            raise VolumeError('ordering', observed=vols[1], limit=vols[0])
        result.update(outer_box_mm3=expected_outer, outer_rel=outer_err)
        terms, reference = vols[1:4], vols[4]
    else:
        if t_shell_mm is not None:
            raise ValueError('Unexpected shell thickness')
        terms, reference = vols, core_box
    closure = abs(math.fsum([*terms, -reference])) / reference
    if not math.isfinite(closure) or closure > MAX_CLOSURE:
        raise VolumeError('closure', observed=closure, limit=MAX_CLOSURE)
    result.update(closure_rel=closure, reference_mm3=reference)
    return result


def _artifact_ready(job: dict[str, Any]) -> bool:
    ready = job.get('artifact_ready', False)
    if type(ready) is not bool:
        raise RuntimeError('Remote artifact_ready must be a boolean')
    return ready


def _validated_client_manifest(job: dict[str, Any]) -> dict[str, tuple[int, str]]:
    """Validate job terminal status and return the unique deliverable (size, sha256) manifest."""
    if not isinstance(job, dict):
        raise RuntimeError('Remote job status must be an object')
    state = job.get('state')
    exit_code = job.get('exit_code')
    raw_manifest = job.get('output_files')
    if not isinstance(raw_manifest, list) or not raw_manifest:
        raise RuntimeError('Remote job missing output_files manifest')
    entries: dict[str, tuple[int, str]] = {}
    names = set()
    for item in raw_manifest:
        if not isinstance(item, dict):
            raise RuntimeError('Invalid output_files entry in remote job')
        name = item.get('name')
        size = item.get('bytes')
        sha = item.get('sha256')
        if (not isinstance(name, str) or not _is_safe_filename(name)
                or type(size) is not int or size < 0
                or not isinstance(sha, str) or not _is_sha256_hex(sha.lower())):
            raise RuntimeError(f'Invalid output_files manifest record: {item!r}')
        if name.casefold() in names:
            raise RuntimeError(f'Duplicate output_files manifest entry: {name!r}')
        names.add(name.casefold())
        entries[name] = (size, sha.lower())
    if 'artifact_ready' in job and not _artifact_ready(job):
        raise RuntimeError('Remote artifact_ready is false with a non-empty output_files manifest')
    inline = job.get('output_json') is not None
    if 'output_json_canonical_sha256' in job:
        if inline or not _is_sha256_hex(job['output_json_canonical_sha256']):
            raise RuntimeError('Invalid remote output.json reference')
    if inline or 'output_json_canonical_sha256' in job:
        if state != 'completed' or 'output.json' not in entries or not 0 < entries['output.json'][0] <= (1 << 20):
            raise RuntimeError('Remote output_json requires a valid output.json manifest entry')
    elif state == 'completed' and 'output.json' in entries:
        raise RuntimeError('Remote output.json manifest entry lacks output_json or its reference')
    if state == 'completed':
        if type(exit_code) is not int or exit_code != 0:
            raise RuntimeError(f'Completed remote job has invalid exit_code: {exit_code!r}')
        return entries
    if state == 'failed':
        if type(exit_code) is not int or exit_code == 0 or job.get('request_id'):
            raise RuntimeError(f'Failed remote job is not deliverable (exit_code={exit_code!r})')
        diag = {k: v for k, v in entries.items() if k == 'ntopcl.log'}
        if not diag:
            raise RuntimeError('Failed remote job has no deliverable diagnostic ntopcl.log')
        return diag
    raise RuntimeError(f'Remote job state {state!r} is not deliverable')


def _same_json_value(left, right):
    """Compare JSON numbers by value. Keep booleans distinct."""
    if type(left) is not type(right):
        return type(left) in (int, float) and type(right) in (int, float) and left == right
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        keys = left.keys()
    elif isinstance(left, list):
        if len(left) != len(right):
            return False
        keys = range(len(left))
    else:
        return left == right and (not isinstance(left, float) or math.isfinite(left))
    for key in keys:
        if not _same_json_value(left[key], right[key]):
            return False
    return True


def _matches_output(job, decoded):
    expected = job.get('output_json_canonical_sha256')
    if expected is not None:
        return hmac.compare_digest(_canonical_json_sha256(decoded), expected)
    return job.get('output_json') is not None and _same_json_value(job['output_json'], decoded)


def _read_verified_output_json(job_url, entry, **options):
    size, sha = entry
    status, data = _http_request(job_url + '/files/output.json', limit=size, **options)
    if status != HTTPStatus.OK or len(data) != size or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), sha):
        raise RuntimeError('Remote output.json does not match the job manifest')
    return read_json(data)


def _restore_split_output(base, job, **options):
    if 'output_json_canonical_sha256' not in job:
        return
    entry = _validated_client_manifest(job)['output.json']
    decoded = _read_verified_output_json(base + _job_path(job['job_id']), entry, **options)
    if not _matches_output(job, decoded):
        raise RuntimeError('Remote output.json does not match the job status')
    job['output_json'] = decoded
    del job['output_json_canonical_sha256']


def _verify_artifact_zip_against_manifest(
    zip_bytes: bytes,
    job: dict[str, Any],
    *,
    max_uncompressed_bytes: int | None = None,
    require_output_json: bool = False,
) -> None:
    expected = _validated_client_manifest(job)
    max_total = DEFAULT_MAX_UPLOAD_BYTES * 2 if max_uncompressed_bytes is None else max_uncompressed_bytes
    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as archive:
        infos = archive.infolist()
        if len(infos) > 128:
            raise ValueError('Too many ZIP entries')
        declared_total = 0
        seen_casefold: set[str] = set()
        seen_names: set[str] = set()
        for info in infos:
            name = info.filename
            declared_total += info.file_size
            if (info.is_dir() or not _is_safe_filename(name) or name != info.orig_filename
                    or name.casefold() in seen_casefold
                    or info.file_size < 0 or info.file_size > DEFAULT_MAX_UPLOAD_BYTES
                    or declared_total > max_total or info.flag_bits & 1
                    or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                    or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError('Invalid ZIP entry')
            if name not in expected:
                raise RuntimeError(f'Unexpected artifact ZIP member: {name!r}')
            exp_size, _ = expected[name]
            if info.file_size != exp_size:
                raise RuntimeError(f'Artifact ZIP member {name!r} declared size disagrees with manifest')
            seen_casefold.add(name.casefold())
            seen_names.add(name)
        if seen_names != set(expected):
            raise RuntimeError(f'Artifact ZIP missing manifest entries: {sorted(set(expected) - seen_names)}')

        actual_total = 0
        for info in infos:
            name = info.filename
            exp_size, exp_sha = expected[name]
            if name == 'output.json' and exp_size > (1 << 20):
                raise RuntimeError('Artifact output.json exceeds 1 MiB limit')
            hasher = hashlib.sha256()
            actual_size = 0
            oj_buf = bytearray() if name == 'output.json' else None
            with archive.open(info, 'r') as src:
                while chunk := src.read(1 << 20):
                    actual_size += len(chunk)
                    actual_total += len(chunk)
                    if actual_size > exp_size or actual_size > DEFAULT_MAX_UPLOAD_BYTES or actual_total > max_total:
                        raise ValueError('Invalid ZIP size')
                    hasher.update(chunk)
                    if oj_buf is not None:
                        if len(oj_buf) + len(chunk) > (1 << 20):
                            raise RuntimeError('Artifact output.json exceeds 1 MiB limit')
                        oj_buf.extend(chunk)
            if actual_size != exp_size or not hmac.compare_digest(hasher.hexdigest(), exp_sha):
                raise RuntimeError(f'Artifact ZIP member {name!r} does not match verified job manifest')
            if oj_buf is not None:
                decoded = read_json(bytes(oj_buf))
                if not _matches_output(job, decoded):
                    raise RuntimeError('Artifact output.json disagrees with inline job output_json')
                if require_output_json:
                    validate_volumes(decoded)


def fetch_remote_output_file(
    server_url: str,
    *,
    token: str,
    job_id: str,
    filename: str,
    dest_path: Path,
    timeout_s: int = 120,
    allow_tailscale_http=False,
) -> Path:
    """Download one named file from a completed remote job and verify it against the job manifest."""
    if not _is_safe_filename(filename):
        raise ValueError(f'Invalid remote output filename: {filename!r}')
    if not _is_safe_filename(job_id):
        raise ValueError(f'Invalid remote job_id: {job_id!r}')
    base = validate_origin(server_url, allow_tailscale_http=allow_tailscale_http, loopback=True)
    opts = {'allow_tailscale_http': True} if allow_tailscale_http else {}
    st_job, raw_job = _http_request(
        f'{base}/v1/jobs/{quote(job_id, safe="")}',
        token=token, **opts,
        timeout_s=min(30, timeout_s),
    )
    if st_job != HTTPStatus.OK:
        raise RuntimeError(f'Remote job status fetch failed for {job_id!r} (HTTP {st_job})')
    job = read_json(raw_job)
    if not isinstance(job, dict) or str(job.get('job_id') or '') != job_id:
        raise RuntimeError(f'Remote job status mismatch for {job_id!r}')
    allowed = _validated_client_manifest(job)
    if filename not in allowed:
        raise RuntimeError(f'Remote job {job_id!r} manifest does not authorize {filename!r}')
    exp_size, exp_sha = allowed[filename]

    st, data = _http_request(
        f'{base}/v1/jobs/{quote(job_id, safe="")}/files/{quote(filename, safe="")}',
        token=token, **opts,
        timeout_s=timeout_s,
        limit=(1 << 20) if filename == 'output.json' else DEFAULT_MAX_UPLOAD_BYTES,
    )
    if st != HTTPStatus.OK:
        raise RuntimeError(f'Remote file download failed for {filename!r} (HTTP {st})')
    if len(data) != exp_size or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), exp_sha):
        raise RuntimeError(f'Remote file {filename!r} digest mismatch against verified job manifest')
    if filename == 'output.json' and job.get('state') == 'completed':
        if len(data) > (1 << 20) or not _matches_output(job, read_json(data)):
            raise RuntimeError('Remote output.json disagrees with inline job output_json')
    dest = dest_path.resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f'.{dest.name}.{uuid.uuid4().hex}.tmp'
    try:
        with tmp.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def submit_remote_build(
    server_url: str,
    *,
    token: str,
    template: str,
    inputs_payload: dict[str, Any],
    bundle_dir: Path | None = None,
    output_dir: Path | None = None,
    save_notebook: bool = False,
    poll_interval_s: float = 2.0,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    expected_template_sha256: str = '',
    upload_manifest: list[dict[str, Any]] | None = None,
    required_outputs: tuple[str, ...] | list[str] = (),
    require_output_json: bool = False,
    allow_tailscale_http=False,
) -> dict[str, Any]:
    """Upload an export bundle, wait for remote nTopCL execution, and verify outputs."""
    if expected_template_sha256 and not _is_sha256_hex(expected_template_sha256.lower()):
        raise ValueError(f'Invalid expected_template_sha256: {expected_template_sha256!r}')

    base = validate_origin(server_url, allow_tailscale_http=allow_tailscale_http, loopback=True)
    opts = {'allow_tailscale_http': True} if allow_tailscale_http else {}
    # Single-read verify-and-pack prevents TOCTOU tampering between verification and ZIP creation.
    payload = _pack_bundle_with_inputs(bundle_dir, inputs_payload, upload_manifest=upload_manifest)
    if _is_route2_submission(template, inputs_payload, payload, has_bundle_dir=bundle_dir is not None):
        _assert_archive_delivery_eligible(io.BytesIO(payload))
    headers = {
        'Content-Type': 'application/zip',
        'X-TM1-Template': quote(template, safe=''),
        'X-TM1-Save-Notebook': 'true' if save_notebook else 'false',
        'X-TM1-Build-Artifact': 'true' if output_dir is not None else 'false',
    }
    if expected_template_sha256:
        headers['X-TM1-Expected-Template-SHA256'] = expected_template_sha256.lower()
    status, raw = _http_request(
        f'{base}/v1/jobs',
        method='POST',
        token=token, **opts,
        headers=headers,
        data=payload,
        timeout_s=max(120, timeout_s),
    )
    if status not in (HTTPStatus.OK, HTTPStatus.ACCEPTED):
        raise RuntimeError(f'Submit failed (HTTP {status}): {raw.decode("utf-8", errors="replace")}')
    job = read_json(raw)
    job_id = str(job.get('job_id') or '')
    if not _is_safe_filename(job_id):
        raise RuntimeError('Submit response missing job_id')
    job_url = f'{base}/v1/jobs/{quote(job_id, safe="")}'

    deadline = time.monotonic() + timeout_s
    while job['state'] in ('queued', 'running'):
        if _artifact_ready(job):
            raise RuntimeError('Remote artifact_ready must be false before completion')
        if time.monotonic() > deadline:
            raise TimeoutError(f'Timed out waiting for remote nTop job {job_id}')
        time.sleep(poll_interval_s)
        st, body = _http_request(job_url, token=token, timeout_s=30, **opts)
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Poll failed (HTTP {st}): {body.decode("utf-8", errors="replace")}')
        job = read_json(body)
        if str(job.get('job_id') or '') != job_id:
            raise RuntimeError(
                f'Poll response job_id mismatch: got {job.get("job_id")!r}, expected {job_id!r}'
            )

    ready = _artifact_ready(job)
    download_dir = output_dir if ready else None
    inline_output = job.get('output_json') is not None
    declares_output = inline_output or 'output_json_canonical_sha256' in job
    if job.get('state') == 'completed':
        if str(job.get('job_id') or '') != job_id:
            raise RuntimeError(f'Completed response job_id mismatch: {job.get("job_id")!r} != {job_id!r}')
        if type(job.get('exit_code')) is not int or job['exit_code'] != 0:
            raise RuntimeError(f'Completed remote job has invalid exit_code: {job.get("exit_code")!r}')
        if job.get('template') != template:
            raise RuntimeError(f'Remote job returned template {job.get("template")!r}, expected {template!r}')
        if expected_template_sha256:
            got_sha = str(job.get('template_sha256') or '').lower()
            if not _is_sha256_hex(got_sha) or not hmac.compare_digest(got_sha, expected_template_sha256.lower()):
                raise RuntimeError(
                    f'Remote job executed template sha256 {got_sha!r}, expected {expected_template_sha256.lower()!r}'
                )
        if output_dir is not None and not ready:
            raise RuntimeError('Download requested but the completed job did not set artifact_ready to true')
        _restore_split_output(base, job, token=token, timeout_s=timeout_s, **opts)
        if require_output_json:
            job.update(validate_volumes(job.get('output_json')))
        if 'output_files' in job or required_outputs or ready or declares_output:
            by_name = _validated_client_manifest(job)
            for req_name in required_outputs:
                entry = by_name.get(req_name)
                if entry is None or entry[0] <= 0:
                    raise RuntimeError(f'Remote job missing non-empty required output {req_name!r}')
            if inline_output and output_dir is None:
                decoded = _read_verified_output_json(
                    job_url, by_name['output.json'], token=token, timeout_s=timeout_s, **opts,
                )
                if not _matches_output(job, decoded):
                    raise RuntimeError('Remote output.json disagrees with inline job output_json')

    elif ready or declares_output or job.get('output_files'):
        _validated_client_manifest(job)

    if download_dir is not None:
        st, zip_bytes = _http_request(
            job_url + '/artifact', token=token, timeout_s=max(120, timeout_s), limit=DEFAULT_MAX_UPLOAD_BYTES, **opts,
        )
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Artifact download failed (HTTP {st})')
        _verify_artifact_zip_against_manifest(
            zip_bytes,
            job,
            max_uncompressed_bytes=DEFAULT_MAX_UPLOAD_BYTES * 2,
            require_output_json=require_output_json,
        )
        extracted = _extract_zip_safely(zip_bytes, download_dir, max_uncompressed_bytes=DEFAULT_MAX_UPLOAD_BYTES * 2)
        job['downloaded_files'] = extracted
        job['downloaded_dir'] = str(download_dir.resolve())
    return job


def _validate_output_json_value(val: Any, label: str, *, allow_zero_scalar: bool = False) -> None:
    if val is None or isinstance(val, bool):
        raise RuntimeError(f'Remote job output.json {label} has invalid value {val!r}')
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval) or (not allow_zero_scalar and fval == 0.0):
            raise RuntimeError(f'Remote job output.json {label} has non-finite or zero value {val!r}')
        return
    if isinstance(val, str):
        sval = val.strip()
        if not sval or sval.lower() in ('nan', '+nan', '-nan', 'inf', '+inf', '-inf', 'infinity', '+infinity', '-infinity'):
            raise RuntimeError(f'Remote job output.json {label} has blank or non-finite string value {val!r}')
        return
    if _is_ntop_scalar_obj(val):
        if val.get('isFinite') is not True:
            raise RuntimeError(f'Remote job output.json {label} scalar wrapper has isFinite={val.get("isFinite")!r}')
        if 'units' in val and not isinstance(val['units'], dict):
            raise RuntimeError(f'Remote job output.json {label} scalar wrapper has invalid units')
        _validate_output_json_value(val.get('val'), f'{label}.val', allow_zero_scalar=allow_zero_scalar)
        return
    if _is_ntop_list_obj(val):
        if 'dim' in val and not isinstance(val['dim'], dict):
            raise RuntimeError(f'Remote job output.json {label} list wrapper has invalid dim')
        _validate_output_json_value(val.get('value'), f'{label}.value', allow_zero_scalar=allow_zero_scalar)
        return
    if isinstance(val, dict):
        if not val:
            raise RuntimeError(f'Remote job output.json {label} has empty object value')
        for k, sub_v in val.items():
            _validate_output_json_value(sub_v, f'{label}.{k}', allow_zero_scalar=True)
        return
    if isinstance(val, list):
        if not val:
            raise RuntimeError(f'Remote job output.json {label} contains an empty value list')
        has_nonzero_num = False
        all_numeric = True
        for sub_i, sub_v in enumerate(val):
            if isinstance(sub_v, (int, float)) and not isinstance(sub_v, bool):
                fsub = float(sub_v)
                if not math.isfinite(fsub):
                    raise RuntimeError(f'Remote job output.json {label}[{sub_i}] contains non-finite entry')
                if fsub != 0.0:
                    has_nonzero_num = True
            elif _is_ntop_scalar_obj(sub_v):
                _validate_output_json_value(sub_v, f'{label}[{sub_i}]', allow_zero_scalar=True)
                if float(sub_v['val']) != 0.0:
                    has_nonzero_num = True
            else:
                all_numeric = False
                _validate_output_json_value(sub_v, f'{label}[{sub_i}]', allow_zero_scalar=False)
        if all_numeric and not has_nonzero_num:
            raise RuntimeError(f'Remote job output.json {label} contains an all-zero numeric list')
        return
    raise RuntimeError(f'Remote job output.json {label} has unsupported value type')


_ASCII_FLOAT_RE = re.compile(r'^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$')
_NONFINITE_TOKENS = frozenset({'nan', '+nan', '-nan', 'inf', '+inf', '-inf', 'infinity', '+infinity', '-infinity'})


def _parse_csv_float(raw: str, label: str) -> float:
    """Parse strict ASCII decimal/scientific float compatible with both Python and NumPy loadtxt."""
    tok = raw.strip()
    if tok.lower() in _NONFINITE_TOKENS:
        raise ValueError(f'{label}: non-finite float {raw!r}')
    if not _ASCII_FLOAT_RE.match(tok):
        raise ValueError(f'{label}: non-ASCII or malformed numeric literal {raw!r}')
    return _parse_finite_float(tok, label)


def _parse_finite_float(raw: Any, label: str) -> float:
    if isinstance(raw, bool):
        raise ValueError(f'{label}: boolean is not a valid float ({raw!r})')
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{label}: cannot parse float from {raw!r}') from exc
    if not math.isfinite(val):
        raise ValueError(f'{label}: non-finite float {raw!r}')
    return val


def _verify_ports_csv_matches(
    ports_csv: Path,
    mapping_ports: list[dict[str, Any]],
    domain_mm: list[float],
) -> None:
    expected_header = [
        'side', 'role', 'face', 'flow_x', 'flow_y', 'flow_z',
        'center_x_mm', 'center_y_mm', 'center_z_mm',
        'x_min_mm', 'x_max_mm', 'y_min_mm', 'y_max_mm', 'z_min_mm', 'z_max_mm',
        'full_face',
    ]
    with ports_csv.open('r', encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != expected_header:
            raise ValueError(f'ports.csv header {reader.fieldnames!r} does not match expected schema')
        rows = list(reader)
    if len(rows) != 4 or len(mapping_ports) != 4:
        raise ValueError(f'Expected 4 ports in ports.csv and ntop_mapping.json, got {len(rows)} and {len(mapping_ports)}')
    expected_order = [('A', 'inlet'), ('A', 'outlet'), ('B', 'inlet'), ('B', 'outlet')]
    for idx, (row, mp, exp_key) in enumerate(zip(rows, mapping_ports, expected_order, strict=True)):
        if None in row or any(v is None for v in row.values()):
            raise ValueError(f'ports.csv row {idx} has missing or extra columns')
        if (row['side'], row['role']) != exp_key or (mp.get('side'), mp.get('role')) != exp_key:
            raise ValueError(f'Port row {idx} identity mismatch against canonical order {exp_key}')
        face = row['face']
        if face != mp.get('face') or len(face) < 5 or face[0] not in _AXIS_INDEX or face[1:] not in ('_min', '_max'):
            raise ValueError(f'Port row {idx} invalid or mismatched face {face!r}')
        axis = _AXIS_INDEX[face[0]]
        is_max = face.endswith('_max')
        sgn = 1 if is_max else -1
        nu = [0, 0, 0]
        nu[axis] = sgn
        expected_flow = [-v for v in nu] if exp_key[1] == 'inlet' else nu
        flow_tokens = [row['flow_x'], row['flow_y'], row['flow_z']]
        if any(tok not in ('-1', '0', '1') for tok in flow_tokens):
            raise ValueError(f'Port row {idx} invalid ASCII flow literal {flow_tokens!r}')
        flow = [int(tok) for tok in flow_tokens]
        if flow != list(mp.get('flow', [])) or flow != expected_flow:
            raise ValueError(f'Port row {idx} flow {flow!r} != expected {expected_flow!r}')

        center = [
            _parse_csv_float(row['center_x_mm'], f'ports[{idx}].center_x_mm'),
            _parse_csv_float(row['center_y_mm'], f'ports[{idx}].center_y_mm'),
            _parse_csv_float(row['center_z_mm'], f'ports[{idx}].center_z_mm'),
        ]
        mp_center = [_parse_finite_float(c, f'mapping.ports[{idx}].center_mm[{d}]') for d, c in enumerate(mp['center_mm'])]
        for d in range(3):
            if abs(center[d] - mp_center[d]) > 1e-6:
                raise ValueError(f'Port row {idx} center mismatch on axis {d}: {center[d]} vs {mp_center[d]}')

        if row['full_face'] not in ('0', '1') or not isinstance(mp.get('full_face'), bool):
            raise ValueError(f'Port row {idx} full_face must be 0/1 in CSV and bool in JSON, got {row["full_face"]!r}')
        full_flag = row['full_face'] == '1'
        if full_flag != mp['full_face']:
            raise ValueError(f'Port row {idx} full_face mismatch: {row["full_face"]!r} vs {mp["full_face"]!r}')

        ranges = [
            [_parse_csv_float(row['x_min_mm'], f'ports[{idx}].x_min_mm'), _parse_csv_float(row['x_max_mm'], f'ports[{idx}].x_max_mm')],
            [_parse_csv_float(row['y_min_mm'], f'ports[{idx}].y_min_mm'), _parse_csv_float(row['y_max_mm'], f'ports[{idx}].y_max_mm')],
            [_parse_csv_float(row['z_min_mm'], f'ports[{idx}].z_min_mm'), _parse_csv_float(row['z_max_mm'], f'ports[{idx}].z_max_mm')],
        ]
        face_coord = domain_mm[axis] if is_max else 0.0
        computed_full = True
        for d in range(3):
            mp_lo = _parse_finite_float(mp['ranges_mm'][d][0], f'mapping.ports[{idx}].ranges_mm[{d}][0]')
            mp_hi = _parse_finite_float(mp['ranges_mm'][d][1], f'mapping.ports[{idx}].ranges_mm[{d}][1]')
            if abs(ranges[d][0] - mp_lo) > 1e-6 or abs(ranges[d][1] - mp_hi) > 1e-6:
                raise ValueError(f'Port row {idx} range mismatch on axis {d}: {ranges[d]} vs {[mp_lo, mp_hi]}')
            if abs(0.5 * (ranges[d][0] + ranges[d][1]) - center[d]) > 1e-6:
                raise ValueError(f'Port row {idx} center {center[d]} disagrees with range {ranges[d]} on axis {d}')
            if d == axis:
                if abs(ranges[d][0] - face_coord) > 1e-6 or abs(ranges[d][1] - face_coord) > 1e-6:
                    raise ValueError(f'Port row {idx} normal range {ranges[d]} does not lie on {face} ({face_coord})')
            else:
                if not (-1e-6 <= ranges[d][0] < ranges[d][1] <= domain_mm[d] + 1e-6):
                    raise ValueError(f'Port row {idx} invalid tangential range {ranges[d]} on axis {d}')
                computed_full = computed_full and abs(ranges[d][0]) <= 1e-6 and abs(ranges[d][1] - domain_mm[d]) <= 1e-6
        if computed_full != full_flag:
            raise ValueError(f'Port row {idx} full_face={full_flag} disagrees with geometry span (expected {computed_full})')


def _validate_point_map_csv(
    path: Path,
    *,
    expected_cols: int,
    counts: list[int],
    domain_mm: list[float],
    cancel=None,
) -> tuple[float, float]:
    """Stream-verify headerless x-fastest point-map CSV and return (min, max) of value column 3."""
    nx, ny, nz = counts
    expected_rows = nx * ny * nz
    hx = domain_mm[0] / (nx - 1)
    hy = domain_mm[1] / (ny - 1)
    hz = domain_mm[2] / (nz - 1)
    row_idx = 0
    v_min = math.inf
    v_max = -math.inf
    with path.open('r', encoding='utf-8', newline='') as stream:
        for line in stream:
            if not row_idx % 512:
                checkpoint(cancel)
            if not line.strip():
                raise ValueError(f'{path.name}: blank line at row {row_idx}')
            parts = line.rstrip('\r\n').split(',')
            if len(parts) != expected_cols:
                raise ValueError(f'{path.name}: row {row_idx} has {len(parts)} columns, expected {expected_cols}')
            vals = [_parse_csv_float(tok, f'{path.name}[{row_idx}]') for tok in parts]
            ix = row_idx % nx
            iy = (row_idx // nx) % ny
            iz = row_idx // (nx * ny)
            if (
                abs(vals[0] - ix * hx) > 1e-7
                or abs(vals[1] - iy * hy) > 1e-7
                or abs(vals[2] - iz * hz) > 1e-7
            ):
                raise ValueError(
                    f'{path.name}: row {row_idx} coordinate ({vals[0]}, {vals[1]}, {vals[2]}) '
                    f'does not match x-fastest grid ({ix * hx}, {iy * hy}, {iz * hz})'
                )
            v_min = min(v_min, vals[3])
            v_max = max(v_max, vals[3])
            row_idx += 1
    if row_idx != expected_rows:
        raise ValueError(f'{path.name}: found {row_idx} rows, expected {expected_rows} ({nx}x{ny}x{nz})')
    return v_min, v_max


def _counts_for_step(domain_mm: list[float], step: float) -> list[int]:
    """Mirror production lattice_qc.counts_for_step rounding in pure stdlib."""
    out: list[int] = []
    for d in domain_mm:
        ratio = d / step
        n = max(1, math.ceil(ratio - 4.0 * math.ulp(ratio)))
        if d / n > step + 4.0 * math.ulp(step):
            n += 1
        out.append(n)
    return out


def _validate_all_phase_grid_csvs(
    root: Path,
    *,
    counts: list[int],
    domain_mm: list[float],
    cancel=None,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Stream-verify all 8 phase/gradient/L/t grid CSVs in lockstep (1e-7 mm cross-file tolerance & L > 2*t > 0)."""
    nx, ny, nz = counts
    expected_rows = nx * ny * nz
    hx = domain_mm[0] / (nx - 1)
    hy = domain_mm[1] / (ny - 1)
    hz = domain_mm[2] / (nz - 1)
    specs = (
        ('phase_x.csv', 4),
        ('phase_y.csv', 4),
        ('phase_z.csv', 4),
        ('grad_phase_x.csv', 6),
        ('grad_phase_y.csv', 6),
        ('grad_phase_z.csv', 6),
        ('Lfield.csv', 4),
        ('tfield.csv', 4),
    )
    l_min = t_min = math.inf
    l_max = t_max = -math.inf
    row_idx = 0
    streams = [(root / fname).open('r', encoding='utf-8', newline='') for fname, _ in specs]
    try:
        try:
            for lines in zip(*streams, strict=True):
                if not row_idx % 512:
                    checkpoint(cancel)
                ix = row_idx % nx
                iy = (row_idx // nx) % ny
                iz = row_idx // (nx * ny)
                ex, ey, ez = ix * hx, iy * hy, iz * hz
                ref_xyz: tuple[float, float, float] | None = None
                l_xyz: tuple[float, float, float] | None = None
                l_val = 0.0
                t_val = 0.0
                for (fname, ncols), raw_line in zip(specs, lines, strict=True):
                    if not raw_line.strip():
                        raise ValueError(f'{fname}: blank line at row {row_idx}')
                    parts = raw_line.rstrip('\r\n').split(',')
                    if len(parts) != ncols:
                        raise ValueError(f'{fname}: row {row_idx} has {len(parts)} columns, expected {ncols}')
                    vals = [_parse_csv_float(tok, f'{fname}[{row_idx}]') for tok in parts]
                    if (
                        abs(vals[0] - ex) > 1e-7
                        or abs(vals[1] - ey) > 1e-7
                        or abs(vals[2] - ez) > 1e-7
                    ):
                        raise ValueError(
                            f'{fname}: row {row_idx} coordinate ({vals[0]}, {vals[1]}, {vals[2]}) '
                            f'does not match x-fastest grid ({ex}, {ey}, {ez})'
                        )
                    if ref_xyz is None:
                        ref_xyz = (vals[0], vals[1], vals[2])
                    elif (
                        abs(vals[0] - ref_xyz[0]) > 1e-7
                        or abs(vals[1] - ref_xyz[1]) > 1e-7
                        or abs(vals[2] - ref_xyz[2]) > 1e-7
                    ):
                        raise ValueError(
                            f'{fname}: row {row_idx} coordinate mismatch against phase_x.csv '
                            f'({vals[:3]} vs {list(ref_xyz)})'
                        )
                    if fname == 'Lfield.csv':
                        l_xyz = (vals[0], vals[1], vals[2])
                        l_val = vals[3]
                    elif fname == 'tfield.csv':
                        if l_xyz is not None and (
                            abs(vals[0] - l_xyz[0]) > 1e-7
                            or abs(vals[1] - l_xyz[1]) > 1e-7
                            or abs(vals[2] - l_xyz[2]) > 1e-7
                        ):
                            raise ValueError(f'Lfield.csv and tfield.csv coordinate mismatch at row {row_idx}')
                        t_val = vals[3]
                if not (t_val > 0.0 and l_val > 2.0 * t_val):
                    raise ValueError(
                        f'Physical geometry violation at row {row_idx}: L={l_val}, t={t_val} (must satisfy L > 2*t > 0)'
                    )
                l_min, l_max = min(l_min, l_val), max(l_max, l_val)
                t_min, t_max = min(t_min, t_val), max(t_max, t_val)
                row_idx += 1
        except ValueError as exc:
            if 'zip()' in str(exc):
                raise ValueError('Grid CSV files (phase/grad/Lfield/tfield) have unequal row counts') from exc
            raise
    finally:
        for stream in streams:
            stream.close()
    if row_idx != expected_rows:
        raise ValueError(f'Grid CSV row count {row_idx} != expected {expected_rows} ({nx}x{ny}x{nz})')
    return (l_min, l_max), (t_min, t_max)


def verify_sealed_v2_bundle(
    bundle_dir: Path,
    *,
    expected_provenance_sha256: str = '',
    cancel=None,
) -> dict[str, Any]:
    """Verify a sealed 14- or 15-file Route 2 nTop package on disk without mutating it."""
    checkpoint(cancel)
    if not _ordinary(bundle_dir, directory=True):
        raise ValueError('Invalid bundle root')
    root = bundle_dir.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f'Bundle directory not found: {root}')

    mapping_path = root / 'ntop_mapping.json'
    prov_path = root / 'provenance.json'
    if not mapping_path.is_file() or not prov_path.is_file():
        raise ValueError(f'{root}: missing ntop_mapping.json or provenance.json')

    if not _ordinary(prov_path) or not _ordinary(mapping_path):
        raise ValueError('Invalid bundle metadata')
    prov_bytes = prov_path.read_bytes()
    actual_prov_sha = hashlib.sha256(prov_bytes).hexdigest()
    if expected_provenance_sha256:
        if not _is_sha256_hex(expected_provenance_sha256.lower()):
            raise ValueError(f'Invalid expected_provenance_sha256: {expected_provenance_sha256!r}')
        if not hmac.compare_digest(actual_prov_sha, expected_provenance_sha256.lower()):
            raise ValueError(
                f'provenance.json sha256 {actual_prov_sha} does not match expected {expected_provenance_sha256}'
            )

    mapping_bytes = mapping_path.read_bytes()
    mapping = read_json(mapping_bytes)
    provenance = read_json(prov_bytes)
    if mapping.get('format') != 'tm1.ntop-reverse-mapping/2':
        raise ValueError(f'Unsupported mapping format: {mapping.get("format")!r}')
    if provenance.get('format') != 'tm1.ntop-provenance/2':
        raise ValueError(f'Unsupported provenance format: {provenance.get("format")!r}')
    if provenance.get('mapping') != 'ntop_mapping.json':
        raise ValueError(f'Unexpected provenance mapping reference: {provenance.get("mapping")!r}')

    ordered_names = tuple(mapping.get('ordered_names') or ())
    if ordered_names not in (_V2_BASE_NAMES, _V2_IMPLICIT_NAMES):
        raise ValueError(f'Unexpected ordered_names in ntop_mapping.json: {ordered_names!r}')
    has_implicit = 'tpms_implicit.csv' in ordered_names

    actual_entries = sorted(p.name for p in root.iterdir())
    if sorted(ordered_names) != actual_entries:
        raise ValueError(f'Bundle files {actual_entries!r} do not match sealed ordered_names {sorted(ordered_names)!r}')
    for rel_name in ordered_names:
        member = root / rel_name
        if not _ordinary(member):
            raise ValueError(f'{rel_name}: must be a regular file')

    mapping_files = mapping.get('files')
    if not isinstance(mapping_files, list) or [f.get('name') for f in mapping_files] != list(ordered_names[:-2]):
        raise ValueError('ntop_mapping.json files list does not match ordered_names')
    for rec in mapping_files:
        checkpoint(cancel)
        member = root / rec['name']
        if member.stat().st_size != int(rec['bytes']):
            raise ValueError(f'{rec["name"]}: size mismatch ({member.stat().st_size} != {rec["bytes"]})')
        actual_sha = _sha256_file(member)
        if not _is_sha256_hex(rec.get('sha256')) or not hmac.compare_digest(actual_sha, rec['sha256']):
            raise ValueError(f'{rec["name"]}: sha256 mismatch ({actual_sha} != {rec.get("sha256")!r})')

    mapping_rec = {
        'name': 'ntop_mapping.json',
        'bytes': len(mapping_bytes),
        'sha256': hashlib.sha256(mapping_bytes).hexdigest(),
    }
    if provenance.get('files') != [*mapping_files, mapping_rec]:
        raise ValueError('provenance.json files manifest does not match ntop_mapping.json')

    # Require all three cryptographic digests to be present, well-formed, and verified.
    phase_info = mapping.get('phase') or {}
    phase_sha_map = phase_info.get('phase_plan_sha256')
    phase_sha_prov = provenance.get('phase_plan_sha256')
    if not _is_sha256_hex(phase_sha_map) or not _is_sha256_hex(phase_sha_prov):
        raise ValueError('Missing or malformed phase_plan_sha256 in ntop_mapping.json or provenance.json')
    if not hmac.compare_digest(phase_sha_map, phase_sha_prov):
        raise ValueError('phase_plan_sha256 mismatch between ntop_mapping.json and provenance.json')

    content_sha = mapping.get('content_sha256')
    if not _is_sha256_hex(content_sha):
        raise ValueError('Missing or malformed content_sha256 in ntop_mapping.json')
    expected_content = _canonical_json_sha256(mapping_files)
    if not hmac.compare_digest(content_sha, expected_content):
        raise ValueError('content_sha256 mismatch against sealed file manifest')

    plan_sha_map = mapping.get('plan_sha256')
    plan_sha_prov = provenance.get('plan_sha256')
    if not _is_sha256_hex(plan_sha_map) or not _is_sha256_hex(plan_sha_prov):
        raise ValueError('Missing or malformed plan_sha256 in ntop_mapping.json or provenance.json')
    if not hmac.compare_digest(plan_sha_map, plan_sha_prov):
        raise ValueError('plan_sha256 mismatch between ntop_mapping.json and provenance.json')
    m_base = {k: v for k, v in mapping.items() if k not in ('files', 'plan_sha256')}
    p_base = {k: v for k, v in provenance.items() if k not in ('files', 'plan_sha256', 'created_utc')}
    expected_plan = _canonical_json_sha256([m_base, p_base])
    if not hmac.compare_digest(plan_sha_map, expected_plan):
        raise ValueError('plan_sha256 does not match canonical [mapping, provenance] digest')

    # Verify implicit metadata matches 14 vs 15 file manifest.
    implicit_info = mapping.get('implicit')
    if not isinstance(implicit_info, dict) or implicit_info.get('requested') is not has_implicit:
        raise ValueError(
            f'implicit.requested ({None if not isinstance(implicit_info, dict) else implicit_info.get("requested")!r}) '
            f'disagrees with presence of tpms_implicit.csv ({has_implicit})'
        )
    if has_implicit:
        if implicit_info.get('eligible') is not True:
            raise ValueError('15-file bundle contains tpms_implicit.csv without implicit.eligible=true')
        if (implicit_info.get('qc') or {}).get('state') != 'pass':
            raise ValueError('15-file bundle requires implicit.qc.state == "pass"')

    # Verify complete production QC block: core/boundary/wall, refinement budget, components, and ports.
    qc = mapping.get('qc')
    if not isinstance(qc, dict):
        raise ValueError('ntop_mapping.json missing qc object')
    if qc.get('export_allowed') is not True:
        raise ValueError(
            f'Bundle QC blocks export (state={qc.get("state")!r}, failures={qc.get("failures")!r}, '
            f'unresolved={qc.get("unresolved")!r})'
        )
    if qc.get('state') not in ('pass', 'warn'):
        raise ValueError(f'Bundle QC state {qc.get("state")!r} is inconsistent with export_allowed=true')
    if qc.get('failures') != [] or qc.get('unresolved') != []:
        raise ValueError(
            f'Bundle QC lists failures={qc.get("failures")!r} or unresolved={qc.get("unresolved")!r} '
            'despite export_allowed=true'
        )
    if qc.get('core') not in ('pass', 'warn'):
        raise ValueError(f'Bundle QC missing or failing core state: {qc.get("core")!r}')
    if qc.get('boundary') not in ('pass', 'warn'):
        raise ValueError(f'Bundle QC missing or failing boundary state: {qc.get("boundary")!r}')
    qc_wall = qc.get('wall')
    if not isinstance(qc_wall, dict) or qc_wall.get('state') not in ('pass', 'warn'):
        raise ValueError(f'Bundle QC missing or failing wall object: {qc_wall!r}')
    if qc_wall.get('certified') is not True:
        raise ValueError(
            'Bundle QC wall.certified must be boolean true '
            '(workstation manufacturing handoff requires analytically certified wall thickness)'
        )
    if type(qc_wall.get('unresolved_count')) is not int or qc_wall.get('unresolved_count') != 0:
        raise ValueError(
            f'Bundle QC wall.unresolved_count={qc_wall.get("unresolved_count")!r} must be integer 0'
        )
    qc_cov = qc.get('coverage')
    if qc_cov not in ('full_voxel', 'screening'):
        raise ValueError(f'Bundle QC coverage {qc_cov!r} is invalid for export_allowed=true')
    sampling = qc.get('sampling')
    if not isinstance(sampling, dict):
        raise ValueError('Bundle QC missing sampling evidence object')
    if sampling.get('coverage') != qc_cov:
        raise ValueError(
            f'Bundle QC coverage mismatch: qc.coverage={qc_cov!r} != qc.sampling.coverage={sampling.get("coverage")!r}'
        )
    if 'resolution_mm' not in sampling:
        raise ValueError('Bundle QC sampling missing resolution_mm')
    req_counts = sampling.get('required_counts')
    samp_counts = sampling.get('counts')
    chk_counts = qc.get('checked_counts')
    for label, arr in (('qc.sampling.required_counts', req_counts), ('qc.sampling.counts', samp_counts), ('qc.checked_counts', chk_counts)):
        if not isinstance(arr, list) or len(arr) != 3 or any(type(v) is not int or v < 1 for v in arr):
            raise ValueError(f'Invalid {label}: {arr!r}')
    req_voxels = sampling.get('required_voxels')
    samp_voxels = sampling.get('voxels')
    if type(req_voxels) is not int or req_voxels != math.prod(req_counts):
        raise ValueError(f'qc.sampling.required_voxels {req_voxels!r} != prod({req_counts!r})')
    if type(samp_voxels) is not int or samp_voxels != math.prod(samp_counts):
        raise ValueError(f'qc.sampling.voxels {samp_voxels!r} != prod({samp_counts!r})')
    chk_voxels = math.prod(chk_counts)
    if chk_voxels > 512_000_000:
        raise ValueError(f'qc.checked_counts total {chk_voxels} exceeds offline 512,000,000 voxel limit')

    ref_vox = qc.get('refinement_voxels')
    if type(ref_vox) is not int or ref_vox < 0:
        raise ValueError(f'Bundle QC missing or invalid non-negative integer refinement_voxels: {ref_vox!r}')
    if ref_vox > 64_000_000:
        raise ValueError(f'Bundle QC refinement_voxels={ref_vox} exceeds offline 64,000,000 extra-sampling budget')
    if qc_cov == 'full_voxel':
        if samp_counts != req_counts:
            raise ValueError(f'full_voxel QC requires sampling.counts {samp_counts!r} == required_counts {req_counts!r}')
        ratios: list[int] = []
        for axis_i, (c_val, r_val) in enumerate(zip(chk_counts, req_counts, strict=True)):
            if c_val < r_val or c_val % r_val != 0:
                raise ValueError(
                    f'full_voxel QC checked_counts[{axis_i}]={c_val} is incompatible with required_counts[{axis_i}]={r_val}'
                )
            ratios.append(c_val // r_val)
        if len(set(ratios)) != 1 or ratios[0] not in (1, 2, 4):
            raise ValueError(
                f'full_voxel QC checked_counts scale ratios {ratios!r} must be uniform in {{1, 2, 4}}'
            )
        min_ref_vox = 0 if ratios[0] == 1 else (8 * samp_voxels if ratios[0] == 2 else 72 * samp_voxels)
        if min_ref_vox > 64_000_000:
            raise ValueError(
                f'full_voxel QC {ratios[0]}x refinement requires at least {min_ref_vox} extra voxels '
                '(exceeds offline 64,000,000 extra-sampling budget)'
            )
        if ref_vox < min_ref_vox:
            raise ValueError(
                f'full_voxel QC refinement_voxels={ref_vox} is below cumulative {ratios[0]}x minimum {min_ref_vox}'
            )
    else:
        if chk_counts != samp_counts:
            raise ValueError(f'screening QC requires checked_counts {chk_counts!r} == sampling.counts {samp_counts!r}')
        if ref_vox != 0:
            raise ValueError(f'screening QC must have refinement_voxels == 0, got {ref_vox!r}')

    comps = qc.get('components')
    if not isinstance(comps, dict) or '6' not in comps or '26' not in comps:
        raise ValueError('Bundle QC missing required components["6"] and components["26"] evidence')
    for adj_key in ('6', '26'):
        adj_map = comps.get(adj_key)
        if not isinstance(adj_map, dict):
            raise ValueError(f'Invalid qc.components[{adj_key!r}]')
        for ph in ('A', 'B', 'S', 'void'):
            if not isinstance(adj_map.get(ph), dict):
                raise ValueError(f'qc.components[{adj_key!r}] missing required phase {ph!r}')
        va = adj_map['A'].get('voxels')
        vb = adj_map['B'].get('voxels')
        vs = adj_map['S'].get('voxels')
        vv = adj_map['void'].get('voxels')
        if any(type(v) is not int or v <= 0 for v in (va, vb, vs)):
            raise ValueError(f'qc.components[{adj_key!r}] phase voxel counts must be positive ints: A={va!r}, B={vb!r}, S={vs!r}')
        if va + vb + vs != chk_voxels:
            raise ValueError(
                f'qc.components[{adj_key!r}] A+B+S ({va + vb + vs}) != prod(checked_counts) ({chk_voxels})'
            )
        if type(vv) is not int or vv != va + vb:
            raise ValueError(f'qc.components[{adj_key!r}] void.voxels ({vv!r}) != A+B ({va + vb})')
        v_cnt = adj_map['void'].get('count')
        if type(v_cnt) is not int or v_cnt < 2:
            raise ValueError(
                f'qc.components[{adj_key!r}].void.count must be >= 2 when both A and B are non-empty and unmixed (got {v_cnt!r})'
            )
        for ph, exp_seed in (('A', 1), ('B', 2), ('S', 4)):
            c_val = adj_map[ph].get('count')
            i_val = adj_map[ph].get('internal')
            mr_ph = adj_map[ph].get('mixed_roots')
            if type(c_val) is not int or c_val < 1:
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].count must be >= 1, got {c_val!r}')
            if type(i_val) is not int or i_val != 0:
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].internal must be 0, got {i_val!r}')
            if type(mr_ph) is not int or mr_ph != 0:
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].mixed_roots must be 0, got {mr_ph!r}')
            main_obj = adj_map[ph].get('main')
            if not isinstance(main_obj, dict):
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].main must be an object')
            if main_obj.get('touches_box') is not True:
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].main.touches_box must be boolean true')
            if type(main_obj.get('seed_mask')) is not int or main_obj['seed_mask'] != exp_seed:
                raise ValueError(
                    f'qc.components[{adj_key!r}][{ph!r}].main.seed_mask={main_obj.get("seed_mask")!r} != {exp_seed}'
                )
            mvox = main_obj.get('voxels')
            if type(mvox) is not int or not (0 < mvox <= adj_map[ph]['voxels']):
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].main.voxels={mvox!r} invalid')
            frags = adj_map[ph].get('fragments', [])
            if not isinstance(frags, list):
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].fragments must be a list')
            if c_val == 1 and (mvox != adj_map[ph]['voxels'] or len(frags) != 0):
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}] count=1 requires main.voxels==voxels and empty fragments')
            if c_val > 1 and mvox >= adj_map[ph]['voxels']:
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}] count>1 requires main.voxels < voxels')
            pa = main_obj.get('port_area_mm2')
            if not isinstance(pa, list) or len(pa) != 4:
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].main.port_area_mm2 must have 4 entries')
            pa_f = [_parse_finite_float(x, f'qc.components[{adj_key}][{ph}].main.port_area_mm2[{i}]') for i, x in enumerate(pa)]
            if any(x < 0.0 for x in pa_f):
                raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].main.port_area_mm2 has negative area')
            exp_pmask = sum(1 << i for i, x in enumerate(pa_f) if x > 0.0)
            if type(main_obj.get('port_mask')) is not int or main_obj['port_mask'] != exp_pmask:
                raise ValueError(
                    f'qc.components[{adj_key!r}][{ph!r}].main.port_mask={main_obj.get("port_mask")!r} != {exp_pmask}'
                )
            for f_idx, frag in enumerate(frags):
                if (
                    not isinstance(frag, dict)
                    or frag.get('touches_box') is not True
                    or type(frag.get('seed_mask')) is not int
                    or frag['seed_mask'] != exp_seed
                    or type(frag.get('voxels')) is not int
                    or not (0 < frag['voxels'] <= adj_map[ph]['voxels'])
                ):
                    raise ValueError(f'qc.components[{adj_key!r}][{ph!r}].fragments[{f_idx}] invalid or trapped')

        mr = adj_map['void'].get('mixed_roots')
        if type(mr) is not int or mr != 0:
            raise ValueError(f'qc.components[{adj_key!r}].void.mixed_roots must be 0, got {mr!r}')
        vi = adj_map['void'].get('internal')
        if type(vi) is not int or vi != 0:
            raise ValueError(f'qc.components[{adj_key!r}].void.internal must be 0, got {vi!r}')
        if v_cnt != adj_map['A']['count'] + adj_map['B']['count']:
            raise ValueError(
                f'qc.components[{adj_key!r}].void.count ({v_cnt}) != A.count + B.count '
                f'({adj_map["A"]["count"] + adj_map["B"]["count"]}) under mixed_roots=0'
            )
        v_main = adj_map['void'].get('main')
        if not isinstance(v_main, dict) or v_main.get('touches_box') is not True:
            raise ValueError(f'qc.components[{adj_key!r}].void.main missing or touches_box != true')
        if type(v_main.get('seed_mask')) is not int or v_main['seed_mask'] not in (1, 2):
            raise ValueError(
                f'qc.components[{adj_key!r}].void.main.seed_mask={v_main.get("seed_mask")!r} indicates mixed or invalid void root'
            )
        vmvox = v_main.get('voxels')
        if type(vmvox) is not int or not (0 < vmvox < vv):
            raise ValueError(f'qc.components[{adj_key!r}].void.main.voxels={vmvox!r} invalid for unmixed void ({vv})')
        v_frags = adj_map['void'].get('fragments', [])
        if not isinstance(v_frags, list):
            raise ValueError(f'qc.components[{adj_key!r}].void.fragments must be a list')
        for f_idx, frag in enumerate(v_frags):
            if (
                not isinstance(frag, dict)
                or frag.get('touches_box') is not True
                or type(frag.get('seed_mask')) is not int
                or frag['seed_mask'] not in (1, 2)
                or type(frag.get('voxels')) is not int
                or not (0 < frag['voxels'] < vv)
            ):
                raise ValueError(
                    f'qc.components[{adj_key!r}].void.fragments[{f_idx}] invalid, trapped, or mixed void root'
                )

    six_c, full_c = comps['6'], comps['26']
    for ph in ('A', 'B', 'S', 'void'):
        if six_c[ph]['voxels'] != full_c[ph]['voxels']:
            raise ValueError(
                f'Bundle QC {ph} voxel count disagrees between 6-adj ({six_c[ph]["voxels"]}) '
                f'and 26-adj ({full_c[ph]["voxels"]})'
            )
    for ph in ('A', 'B', 'S'):
        if full_c[ph]['count'] != six_c[ph]['count']:
            raise ValueError(
                f'Bundle QC {ph} component count mismatch between 6-adj ({six_c[ph]["count"]}) '
                f'and 26-adj ({full_c[ph]["count"]})'
            )

    qc_ports = qc.get('ports')
    if not isinstance(qc_ports, list) or len(qc_ports) != 4:
        raise ValueError(f'Bundle QC missing 4 port opening records: {qc_ports!r}')

    # Verify domain, counts, mandatory units, topology, wall/formula consistency, and Jacobian row order.
    if mapping.get('coordinate_units') != 'mm':
        raise ValueError(f'Unsupported coordinate_units: {mapping.get("coordinate_units")!r}')
    raw_dom = mapping.get('domain_mm')
    if not isinstance(raw_dom, list) or len(raw_dom) != 3:
        raise ValueError(f'Invalid domain_mm: {raw_dom!r}')
    domain_mm = [_parse_finite_float(v, f'domain_mm[{i}]') for i, v in enumerate(raw_dom)]
    if any(v <= 0.0 for v in domain_mm):
        raise ValueError(f'domain_mm must be strictly positive: {domain_mm!r}')

    raw_counts = mapping.get('counts')
    if (
        not isinstance(raw_counts, list)
        or len(raw_counts) != 3
        or any(type(c) is not int or c < 2 for c in raw_counts)
    ):
        raise ValueError(f'Invalid counts in ntop_mapping.json: {raw_counts!r}')

    if phase_info.get('jacobian_rows') != ['x', 'y', 'z']:
        raise ValueError(f'Missing or unsupported phase.jacobian_rows: {phase_info.get("jacobian_rows")!r}')
    if phase_info.get('phase_units') != 'rad' or phase_info.get('gradient_units') != 'rad/mm':
        raise ValueError(
            f'Missing or unsupported phase units: phase={phase_info.get("phase_units")!r}, '
            f'grad={phase_info.get("gradient_units")!r}'
        )

    expected_units = {
        'Lfield.csv': 'mm', 'tfield.csv': 'mm', 'geometry.csv': 'mm', 'controls.csv': 'mm', 'ports.csv': 'mm',
        'phase_x.csv': 'rad', 'phase_y.csv': 'rad', 'phase_z.csv': 'rad',
        'grad_phase_x.csv': 'rad/mm', 'grad_phase_y.csv': 'rad/mm', 'grad_phase_z.csv': 'rad/mm',
    }
    if has_implicit:
        expected_units['tpms_implicit.csv'] = 'mm'
    units_by_file = mapping.get('field_units_by_file')
    if units_by_file != expected_units:
        raise ValueError(f'Missing or invalid field_units_by_file: {units_by_file!r} (expected {expected_units!r})')

    tpms = mapping.get('tpms') or {}
    wall = mapping.get('wall') or {}
    formula = mapping.get('formula') or {}
    topology = str(tpms.get('topology') or '')
    if topology not in ('Gyroid', 'Diamond'):
        raise ValueError(f'Unsupported tpms.topology: {topology!r}')
    if formula.get('topology') != topology:
        raise ValueError(f'formula.topology {formula.get("topology")!r} != tpms.topology {topology!r}')
    f_dom_raw = formula.get('domain_mm')
    if not isinstance(f_dom_raw, list) or len(f_dom_raw) != 3:
        raise ValueError(f'Missing or invalid formula.domain_mm: {f_dom_raw!r}')
    f_dom = [_parse_finite_float(v, f'formula.domain_mm[{i}]') for i, v in enumerate(f_dom_raw)]
    if any(abs(a - b) > 1e-6 for a, b in zip(f_dom, domain_mm, strict=True)):
        raise ValueError(f'formula.domain_mm {f_dom!r} != mapping.domain_mm {domain_mm!r}')

    eps_g = _parse_finite_float(wall.get('epsG'), 'wall.epsG')
    g_max = _parse_finite_float(wall.get('Gmax'), 'wall.Gmax')
    r_mm = _parse_finite_float(wall.get('R_mm'), 'wall.R_mm')
    if eps_g <= 0.0 or g_max <= 0.0 or r_mm <= 0.0:
        raise ValueError(f'wall parameters must be strictly positive (epsG={eps_g}, Gmax={g_max}, R_mm={r_mm})')

    for f_key, w_val, w_name in (('epsG', eps_g, 'wall.epsG'), ('Gmax', g_max, 'wall.Gmax'), ('R', r_mm, 'wall.R_mm')):
        if f_key not in formula:
            raise ValueError(f'formula missing {f_key} required to cross-check {w_name}')
        f_val = _parse_finite_float(formula.get(f_key), f'formula.{f_key}')
        if abs(f_val - w_val) > 1e-12 * max(1.0, abs(w_val)):
            raise ValueError(f'formula.{f_key} ({f_val}) disagrees with {w_name} ({w_val})')

    delta_vals = [
        _parse_finite_float(v, name)
        for name, v in (
            ('tpms.delta_levelset', tpms.get('delta_levelset')),
            ('wall.delta', wall.get('delta')),
            ('formula.delta', formula.get('delta')),
        )
    ]
    if any(abs(v - delta_vals[0]) > 1e-12 for v in delta_vals):
        raise ValueError(f'Inconsistent delta values across mapping sections: {delta_vals!r}')

    ports = mapping.get('ports')
    if not isinstance(ports, list):
        raise ValueError('ntop_mapping.json missing ports list')
    _verify_ports_csv_matches(root / 'ports.csv', ports, domain_mm)

    # Bind qc.ports strictly to mapping.ports order, face, window area, and 6-adj main.port_area_mm2/port_mask.
    for p_idx, (m_port, q_port) in enumerate(zip(ports, qc_ports, strict=True)):
        if not isinstance(q_port, dict):
            raise ValueError(f'qc.ports[{p_idx}] must be an object')
        for key in ('side', 'role', 'face'):
            if q_port.get(key) != m_port.get(key):
                raise ValueError(
                    f'qc.ports[{p_idx}].{key}={q_port.get(key)!r} does not match ports[{p_idx}].{key}={m_port.get(key)!r}'
                )
        axis_i = _AXIS_INDEX[str(m_port['face'])[0]]
        tang = [d for d in range(3) if d != axis_i]
        win_area = (
            (float(m_port['ranges_mm'][tang[0]][1]) - float(m_port['ranges_mm'][tang[0]][0]))
            * (float(m_port['ranges_mm'][tang[1]][1]) - float(m_port['ranges_mm'][tang[1]][0]))
        )
        own_a = _parse_finite_float(q_port.get('own_mm2'), f'qc.ports[{p_idx}].own_mm2')
        conn_a = _parse_finite_float(q_port.get('connected_mm2'), f'qc.ports[{p_idx}].connected_mm2')
        opp_a = _parse_finite_float(q_port.get('opposite_mm2'), f'qc.ports[{p_idx}].opposite_mm2')
        sol_a = _parse_finite_float(q_port.get('solid_mm2'), f'qc.ports[{p_idx}].solid_mm2')
        area_tol = 1e-5 * max(1.0, win_area)
        if own_a <= 0.0 or conn_a <= 0.0:
            raise ValueError(f'qc.ports[{p_idx}] reports blocked port (own_mm2={own_a}, connected_mm2={conn_a})')
        if opp_a < 0.0 or sol_a < 0.0:
            raise ValueError(f'qc.ports[{p_idx}] has negative opposite/solid area ({opp_a}, {sol_a})')
        if conn_a > own_a + area_tol or own_a > win_area + area_tol:
            raise ValueError(
                f'qc.ports[{p_idx}] area hierarchy violated (connected={conn_a}, own={own_a}, window={win_area})'
            )
        if abs((own_a + opp_a + sol_a) - win_area) > area_tol:
            raise ValueError(
                f'qc.ports[{p_idx}] own+opposite+solid ({own_a + opp_a + sol_a}) != window area ({win_area})'
            )
        side_key = str(m_port['side'])
        main_pa = float(six_c[side_key]['main']['port_area_mm2'][p_idx])
        if abs(main_pa - conn_a) > 1e-5 * max(1.0, conn_a):
            raise ValueError(
                f'qc.ports[{p_idx}].connected_mm2 ({conn_a}) disagrees with '
                f'components["6"][{side_key!r}].main.port_area_mm2[{p_idx}] ({main_pa})'
            )
        if (six_c[side_key]['main']['port_mask'] & (1 << p_idx)) == 0:
            raise ValueError(
                f'components["6"][{side_key!r}].main.port_mask ({six_c[side_key]["main"]["port_mask"]}) missing bit for port {p_idx}'
            )
        full_pa = float(full_c[side_key]['main']['port_area_mm2'][p_idx])
        if not (conn_a - area_tol <= full_pa <= own_a + area_tol):
            raise ValueError(
                f'components["26"][{side_key!r}].main.port_area_mm2[{p_idx}] ({full_pa}) '
                f'inconsistent with [connected={conn_a}, own={own_a}]'
            )
        if (full_c[side_key]['main']['port_mask'] & (1 << p_idx)) == 0:
            raise ValueError(
                f'components["26"][{side_key!r}].main.port_mask ({full_c[side_key]["main"]["port_mask"]}) missing bit for port {p_idx}'
            )

    # Lockstep-validate all 8 grid CSVs (phase/grad/L/t) enforcing 1e-7 mm cross-file alignment & L > 2*t > 0.
    (l_min, l_max), (t_min, t_max) = _validate_all_phase_grid_csvs(
        root, counts=raw_counts, domain_mm=domain_mm, cancel=cancel
    )
    fields_meta = mapping.get('fields') or {}
    decl_l = fields_meta.get('L') or {}
    decl_t = fields_meta.get('t') or {}
    for label, actual, declared in (
        ('fields.L.min_mm', l_min, decl_l.get('min_mm')),
        ('fields.L.max_mm', l_max, decl_l.get('max_mm')),
        ('fields.t.min_mm', t_min, decl_t.get('min_mm')),
        ('fields.t.max_mm', t_max, decl_t.get('max_mm')),
    ):
        d_val = _parse_finite_float(declared, label)
        if abs(actual - d_val) > 1e-5 * max(1.0, abs(d_val)):
            raise ValueError(f'{label} ({d_val}) disagrees with CSV data ({actual})')

    # formula.t_min may be a continuous Bernstein conservative lower bound strictly below nodal CSV min(t).
    formula_t_min = _parse_finite_float(formula.get('t_min'), 'formula.t_min')
    if not (0.0 < formula_t_min <= t_min + 1e-9):
        raise ValueError(
            f'formula.t_min ({formula_t_min}) must satisfy 0 < formula.t_min <= CSV min(t) ({t_min})'
        )
    if 'residual_limit_mm' in wall:
        res_lim = _parse_finite_float(wall.get('residual_limit_mm'), 'wall.residual_limit_mm')
        if abs(res_lim - 1e-4 * formula_t_min) > 1e-9 * max(1.0, 1e-4 * formula_t_min):
            raise ValueError(f'wall.residual_limit_mm ({res_lim}) != 1e-4 * formula.t_min ({1e-4 * formula_t_min})')
    if 'tangent_limit_mm' in wall:
        tan_lim = _parse_finite_float(wall.get('tangent_limit_mm'), 'wall.tangent_limit_mm')
        if abs(tan_lim - 1e-3 * formula_t_min) > 1e-9 * max(1.0, 1e-3 * formula_t_min):
            raise ValueError(f'wall.tangent_limit_mm ({tan_lim}) != 1e-3 * formula.t_min ({1e-3 * formula_t_min})')
    if r_mm < t_max - 1e-9:
        raise ValueError(f'wall.R_mm ({r_mm}) is smaller than maximum wall thickness t_max ({t_max})')

    # Cross-check QC required_counts and resolution_mm against physical step <= min(t_min/3, L_min/12).
    step_upper = min(formula_t_min / 3.0, l_min / 12.0)
    min_req_counts = _counts_for_step(domain_mm, step_upper)
    for axis_i, (r_val, lb_val) in enumerate(zip(req_counts, min_req_counts, strict=True)):
        if r_val < lb_val:
            raise ValueError(
                f'qc.sampling.required_counts[{axis_i}]={r_val} is below physical resolution lower bound '
                f'{lb_val} (domain={domain_mm[axis_i]} mm, step <= {step_upper:.6g} mm)'
            )
    res_mm = sampling.get('resolution_mm')
    if not isinstance(res_mm, list) or len(res_mm) != 3:
        raise ValueError(f'Invalid qc.sampling.resolution_mm: {res_mm!r}')
    for axis_i, raw_r in enumerate(res_mm):
        r_step = _parse_finite_float(raw_r, f'qc.sampling.resolution_mm[{axis_i}]')
        exp_step = domain_mm[axis_i] / samp_counts[axis_i]
        if abs(r_step - exp_step) > 1e-9 * max(1.0, exp_step):
            raise ValueError(
                f'qc.sampling.resolution_mm[{axis_i}]={r_step} disagrees with domain/counts ({exp_step})'
            )

    if has_implicit:
        imp_counts = implicit_info.get('requested_counts')
        if (
            not isinstance(imp_counts, list)
            or len(imp_counts) != 3
            or any(type(c) is not int or c < 2 for c in imp_counts)
        ):
            raise ValueError(f'Invalid implicit.requested_counts for 15-file bundle: {imp_counts!r}')
        _validate_point_map_csv(root / 'tpms_implicit.csv', expected_cols=4, counts=imp_counts, domain_mm=domain_mm, cancel=cancel)

    return {
        'bundle_dir': root,
        'mapping': mapping,
        'provenance': provenance,
        'ordered_names': ordered_names,
        'mapping_sha256': mapping_rec['sha256'],
        'provenance_sha256': actual_prov_sha,
    }


def compute_port_boxes_mm(
    ports: list[dict[str, Any]],
    domain_mm: list[float],
    *,
    t_shell_mm: float,
    eta_mm: float,
) -> dict[str, list[float]]:
    """Compute the eight 3A extruded port-box corners Ai_lo..Bo_hi in mm."""
    if not isinstance(domain_mm, list) or len(domain_mm) != 3:
        raise ValueError(f'domain_mm must have 3 positive entries, got {domain_mm!r}')
    dom = [_parse_finite_float(v, f'domain_mm[{i}]') for i, v in enumerate(domain_mm)]
    if any(v <= 0.0 for v in dom):
        raise ValueError(f'domain_mm must be positive finite, got {dom!r}')
    if isinstance(t_shell_mm, bool) or not (math.isfinite(t_shell_mm) and t_shell_mm > 0):
        raise ValueError(f't_shell_mm must be positive finite, got {t_shell_mm!r}')
    if isinstance(eta_mm, bool) or not (math.isfinite(eta_mm) and 0.0 < eta_mm < 0.5 * t_shell_mm):
        raise ValueError(f'eta_mm={eta_mm!r} must satisfy 0 < eta_mm < t_shell_mm / 2 ({0.5 * t_shell_mm})')
    if len(ports) != 4:
        raise ValueError(f'Expected 4 ports, found {len(ports)}')

    names = {
        ('A', 'inlet'): ('Ai_lo', 'Ai_hi'),
        ('A', 'outlet'): ('Ao_lo', 'Ao_hi'),
        ('B', 'inlet'): ('Bi_lo', 'Bi_hi'),
        ('B', 'outlet'): ('Bo_lo', 'Bo_hi'),
    }
    parsed_ports: list[tuple[tuple[str, str], str, int, list[float], list[float]]] = []
    seen_pairs: set[tuple[str, str]] = set()
    out: dict[str, list[float]] = {}
    for port in ports:
        pair = (port['side'], port['role'])
        if pair not in names or pair in seen_pairs:
            raise ValueError(f'Unexpected or duplicate port identity {pair!r}')
        seen_pairs.add(pair)
        face = str(port['face'])
        if len(face) < 5 or face[0] not in _AXIS_INDEX or face[1:] not in ('_min', '_max'):
            raise ValueError(f'Invalid port face {face!r}')
        axis = _AXIS_INDEX[face[0]]
        is_max = face.endswith('_max')
        sgn = 1.0 if is_max else -1.0
        nu = [0, 0, 0]
        nu[axis] = int(sgn)
        expected_flow = [-v for v in nu] if port['role'] == 'inlet' else nu
        if any(isinstance(x, bool) for x in port['flow']) or list(port['flow']) != expected_flow:
            raise ValueError(f'Port {pair} flow {port["flow"]!r} != expected {expected_flow!r}')
        lo = [_parse_finite_float(port['ranges_mm'][d][0], f'port {pair} lo[{d}]') for d in range(3)]
        hi = [_parse_finite_float(port['ranges_mm'][d][1], f'port {pair} hi[{d}]') for d in range(3)]
        for d in range(3):
            if d != axis and not (-1e-6 <= lo[d] < hi[d] <= dom[d] + 1e-6):
                raise ValueError(f'Invalid tangential port range on axis {d}: [{lo[d]}, {hi[d]}]')
        face_coord = dom[axis] if is_max else 0.0
        if abs(lo[axis] - face_coord) > 1e-6 or abs(hi[axis] - face_coord) > 1e-6:
            raise ValueError(f'Port {pair} normal coordinate [{lo[axis]}, {hi[axis]}] does not lie on {face}')
        parsed_ports.append((pair, face, axis, list(lo), list(hi)))

        a = face_coord - sgn * eta_mm
        b = face_coord + sgn * (t_shell_mm + eta_mm)
        box_lo, box_hi = list(lo), list(hi)
        box_lo[axis], box_hi[axis] = (a, b) if a <= b else (b, a)
        lo_key, hi_key = names[pair]
        out[lo_key] = box_lo
        out[hi_key] = box_hi

    # Reject ANY two ports on the same face that overlap or touch (both opposite-side and same-side).
    for i in range(4):
        pair_i, face_i, axis_i, lo_i, hi_i = parsed_ports[i]
        for j in range(i + 1, 4):
            pair_j, face_j, _, lo_j, hi_j = parsed_ports[j]
            if face_i != face_j:
                continue
            overlap = True
            for d in range(3):
                if d == axis_i:
                    continue
                if hi_i[d] < lo_j[d] - 1e-6 or hi_j[d] < lo_i[d] - 1e-6:
                    overlap = False
                    break
            if overlap:
                raise ValueError(
                    f'Same-face ports ({pair_i[0]} {pair_i[1]} and {pair_j[0]} {pair_j[1]} on {face_i}) '
                    'overlap or touch; separate windows or a custom manifold is required'
                )

    if len(out) != 8:
        raise ValueError(f'Expected 8 port box corners, computed {len(out)}')
    return out


def _convert_length_mm(value_mm: float, units: Any, field_name: str) -> float:
    val = _parse_finite_float(value_mm, field_name)
    if not isinstance(units, str) or not units.strip():
        raise ValueError(f'Template length input {field_name!r} must declare explicit units (mm, m, or cm), got {units!r}')
    u = units.strip().lower()
    if u == 'mm':
        return val
    if u == 'm':
        return val * 1e-3
    if u == 'cm':
        return val * 0.1
    raise ValueError(f'Unsupported nTop length unit for {field_name!r}: {units!r}')


_STAGE_TEMPLATE_MAP: dict[tuple[str, str], str] = {
    ('implicit', 'Gyroid'): 'tpms_implicit.ntop',
    ('implicit', 'Diamond'): 'tpms_implicit.ntop',
    ('phase', 'Gyroid'): 'tpms_phase_gyroid.ntop',
    ('phase', 'Diamond'): 'tpms_phase_diamond.ntop',
    ('shell', 'Gyroid'): 'tpms_shelled_gyroid.ntop',
    ('shell', 'Diamond'): 'tpms_shelled_diamond.ntop',
    ('phase_ntop', 'Gyroid'): 'tpms_phase_gyroid_ntop.ntop',
    ('phase_ntop', 'Diamond'): 'tpms_phase_diamond_ntop.ntop',
    ('shell_ntop', 'Gyroid'): 'tpms_shelled_gyroid_ntop.ntop',
    ('shell_ntop', 'Diamond'): 'tpms_shelled_diamond_ntop.ntop',
}


def _resolve_stage_template(stage: str, topology: str, custom_template: str) -> str:
    key = (stage, topology)
    if key not in _STAGE_TEMPLATE_MAP:
        raise ValueError(f'Unsupported stage/topology combination: {key!r}')
    expected_default = _STAGE_TEMPLATE_MAP[key]
    if not custom_template:
        return expected_default
    if not _is_safe_filename(custom_template, suffix='.ntop'):
        raise ValueError(f'Invalid template name: {custom_template!r}')
    if stage in ('phase', 'shell', 'phase_ntop', 'shell_ntop'):
        other_topo = 'diamond' if topology == 'Gyroid' else 'gyroid'
        low = custom_template.lower()
        if other_topo in low or topology.lower() not in low:
            raise ValueError(f'Template {custom_template!r} does not match bundle topology {topology!r}')
    return custom_template


def _build_probe_points_mm(mapping: dict[str, Any]) -> list[list[float]]:
    probes = (mapping.get('formula') or {}).get('probes') or []
    pts: list[list[float]] = []
    for i, entry in enumerate(probes):
        xyz = entry.get('xyz_mm')
        if not isinstance(xyz, list) or len(xyz) != 3:
            raise ValueError(f'Invalid formula probe coordinate at index {i}: {xyz!r}')
        pts.append([_parse_finite_float(c, f'formula.probes[{i}].xyz_mm[{d}]') for d, c in enumerate(xyz)])
    if not pts:
        raise ValueError('ntop_mapping.json formula.probes is empty')
    return pts


_EXACT_INPUTS_BY_STAGE: dict[str, frozenset[str]] = {
    'implicit': frozenset({'implicit_csv', 'Lx_mm', 'Ly_mm', 'Lz_mm', 'output_stl', 'mesh_tol_mm'}),
    'phase': frozenset({
        'phase_x_csv', 'phase_y_csv', 'phase_z_csv',
        'grad_phase_x_csv', 'grad_phase_y_csv', 'grad_phase_z_csv',
        'tfield_csv', 'Lx_mm', 'Ly_mm', 'Lz_mm',
        'delta_levelset', 'epsG', 'Gmax', 'R_mm', 'mesh_tol_mm', 'output_stl',
        'probe_in_csv', 'probe_out_csv',
    }),
    'phase_ntop': frozenset({
        'phase_x_csv', 'phase_y_csv', 'phase_z_csv',
        'grad_phase_x_csv', 'grad_phase_y_csv', 'grad_phase_z_csv',
        'tfield_csv', 'Lx_mm', 'Ly_mm', 'Lz_mm',
        'delta_levelset', 'epsG', 'Gmax', 'R_mm',
        'probe_in_csv', 'probe_out_csv',
    }),
    'shell': frozenset({
        'phase_x_csv', 'phase_y_csv', 'phase_z_csv',
        'grad_phase_x_csv', 'grad_phase_y_csv', 'grad_phase_z_csv',
        'tfield_csv', 'Lx_mm', 'Ly_mm', 'Lz_mm',
        'delta_levelset', 'epsG', 'Gmax', 'R_mm', 'mesh_tol_mm', 'output_stl',
        'probe_in_csv', 'probe_out_csv',
        't_shell_mm',
        'Ai_lo', 'Ai_hi', 'Ao_lo', 'Ao_hi', 'Bi_lo', 'Bi_hi', 'Bo_lo', 'Bo_hi',
    }),
    'shell_ntop': frozenset({
        'phase_x_csv', 'phase_y_csv', 'phase_z_csv',
        'grad_phase_x_csv', 'grad_phase_y_csv', 'grad_phase_z_csv',
        'tfield_csv', 'Lx_mm', 'Ly_mm', 'Lz_mm',
        'delta_levelset', 'epsG', 'Gmax', 'R_mm',
        'probe_in_csv', 'probe_out_csv',
        't_shell_mm',
        'Ai_lo', 'Ai_hi', 'Ao_lo', 'Ao_hi', 'Bi_lo', 'Bi_hi', 'Bo_lo', 'Bo_hi',
    }),
}

_FILE_PATH_KEYS = frozenset({
    'implicit_csv', 'phase_x_csv', 'phase_y_csv', 'phase_z_csv',
    'grad_phase_x_csv', 'grad_phase_y_csv', 'grad_phase_z_csv',
    'tfield_csv', 'output_stl', 'probe_in_csv', 'probe_out_csv',
})
_LENGTH_SCALAR_KEYS = frozenset({'Lx_mm', 'Ly_mm', 'Lz_mm', 'R_mm', 'mesh_tol_mm', 't_shell_mm'})
_POINT_KEYS = frozenset({'Ai_lo', 'Ai_hi', 'Ao_lo', 'Ao_hi', 'Bi_lo', 'Bi_hi', 'Bo_lo', 'Bo_hi'})
_DIMENSIONLESS_SCALAR_KEYS = frozenset({'delta_levelset', 'epsG', 'Gmax'})


def derive_inputs(mapping, stage, schema_doc, resolved_template, expected_template_sha256, t_shell_mm, mesh_tol_mm):
    is_ntop_only = stage.endswith('_ntop')
    domain_mm = [float(v) for v in mapping['domain_mm']]
    if type(schema_doc.get('exit_code')) is not int or schema_doc['exit_code'] != 0:
        raise RuntimeError(f'Remote template schema extraction failed: exit_code={schema_doc.get("exit_code")!r}')
    if schema_doc.get('template') != resolved_template:
        raise ValueError(
            f'Schema template name {schema_doc.get("template")!r} does not match expected {resolved_template!r}'
        )
    actual_tpl_sha = str(schema_doc.get('template_sha256') or '').lower()
    if not _is_sha256_hex(actual_tpl_sha):
        raise ValueError(f'Template schema missing valid template_sha256: {schema_doc.get("template_sha256")!r}')
    if expected_template_sha256:
        if not _is_sha256_hex(expected_template_sha256.lower()):
            raise ValueError(f'Invalid expected_template_sha256: {expected_template_sha256!r}')
        if not hmac.compare_digest(actual_tpl_sha, expected_template_sha256.lower()):
            raise ValueError(
                f'Template sha256 {actual_tpl_sha!r} does not match expected {expected_template_sha256!r}'
            )
    in_tpl = schema_doc.get('input_template')
    if not isinstance(in_tpl, dict) or not isinstance(in_tpl.get('inputs'), list) or not in_tpl['inputs']:
        raise ValueError('Template schema has no valid input_template.inputs list')

    wall = mapping['wall']
    tpms = mapping['tpms']
    delta_val = float(tpms['delta_levelset'])

    values_mm: dict[str, Any] = {
        'implicit_csv': '{{INPUT_DIR}}/tpms_implicit.csv',
        'phase_x_csv': '{{INPUT_DIR}}/phase_x.csv',
        'phase_y_csv': '{{INPUT_DIR}}/phase_y.csv',
        'phase_z_csv': '{{INPUT_DIR}}/phase_z.csv',
        'grad_phase_x_csv': '{{INPUT_DIR}}/grad_phase_x.csv',
        'grad_phase_y_csv': '{{INPUT_DIR}}/grad_phase_y.csv',
        'grad_phase_z_csv': '{{INPUT_DIR}}/grad_phase_z.csv',
        'tfield_csv': '{{INPUT_DIR}}/tfield.csv',
        'Lx_mm': domain_mm[0],
        'Ly_mm': domain_mm[1],
        'Lz_mm': domain_mm[2],
        'delta_levelset': delta_val,
        'epsG': float(wall['epsG']),
        'Gmax': float(wall['Gmax']),
        'R_mm': float(wall['R_mm']),
        'mesh_tol_mm': float(mesh_tol_mm),
        'output_stl': '{{OUTPUT_DIR}}/FinalBody.stl' if stage == 'shell' else '{{OUTPUT_DIR}}/CoreBody.stl',
        'probe_in_csv': '{{INPUT_DIR}}/job_probes.csv',
        'probe_out_csv': '{{OUTPUT_DIR}}/probe_values.csv',
    }

    eta_mm: float | None = None
    port_boxes: dict[str, list[float]] = {}
    if stage in ('shell', 'shell_ntop'):
        eta_mm = _compute_shell_eta_mm(stage, None if is_ntop_only else mesh_tol_mm)
        if eta_mm >= 0.5 * t_shell_mm:
            raise ValueError(
                f'eta_mm={eta_mm} >= t_shell_mm/2 ({0.5 * t_shell_mm}); '
                'reduce mesh_tol_mm or increase t_shell_mm'
            )
        port_boxes = compute_port_boxes_mm(mapping['ports'], domain_mm, t_shell_mm=t_shell_mm, eta_mm=eta_mm)
        values_mm['t_shell_mm'] = float(t_shell_mm)
        values_mm.update(port_boxes)

    expected_stage_names = _EXACT_INPUTS_BY_STAGE[stage]
    filled_inputs: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for spec in in_tpl['inputs']:
        if not isinstance(spec, dict):
            raise ValueError(f'Template input entry must be an object: {spec!r}')
        name = str(spec.get('name', ''))
        if not isinstance(name, str) or not name or name in seen_names:
            raise ValueError(f'Invalid or duplicate template input name: {name!r}')
        seen_names.add(name)
        if name not in expected_stage_names:
            raise ValueError(f'Template {resolved_template!r} contains unexpected input {name!r} for stage={stage}')
        entry = dict(spec)
        in_type = str(entry.get('type', '')).strip().lower()
        units = entry.get('units')
        raw_val = values_mm[name]
        if name in _FILE_PATH_KEYS:
            if in_type != 'file_path':
                raise ValueError(f'Input {name!r} must have type="file_path", got {in_type!r}')
            if units not in (None, ''):
                raise ValueError(f'File path input {name!r} must not declare units ({units!r})')
            entry['value'] = str(raw_val)
        elif name in _LENGTH_SCALAR_KEYS:
            if in_type not in ('real', 'scalar'):
                raise ValueError(f'Length input {name!r} must have type="real" or "scalar", got {in_type!r}')
            entry['value'] = _convert_length_mm(float(raw_val), units, name)
        elif name in _POINT_KEYS:
            if in_type != 'point':
                raise ValueError(f'Point input {name!r} must have type="point", got {in_type!r}')
            entry['value'] = [_convert_length_mm(float(c), units, f'{name}[{d}]') for d, c in enumerate(raw_val)]
        elif name in _DIMENSIONLESS_SCALAR_KEYS:
            if in_type not in ('real', 'scalar'):
                raise ValueError(f'Dimensionless input {name!r} must have type="real" or "scalar", got {in_type!r}')
            if units not in (None, '', '1', 'dimensionless'):
                raise ValueError(f'Dimensionless input {name!r} must not declare physical units ({units!r})')
            entry['value'] = _parse_finite_float(raw_val, name)
        else:
            raise ValueError(f'Unhandled input {name!r}')
        filled_inputs.append(entry)

    missing_required = sorted(expected_stage_names - seen_names)
    if missing_required:
        raise ValueError(
            f'Template {resolved_template!r} schema is missing required inputs for stage={stage}: {missing_required}'
        )

    inputs_doc = {
        'description': str(in_tpl.get('description', '')),
        'title': str(in_tpl.get('title', resolved_template)),
        'inputs': filled_inputs,
    }
    return inputs_doc, eta_mm, port_boxes


def probe_bytes_for(mapping):
    return ''.join(f'{x:.17g},{y:.17g},{z:.17g}\n' for x, y, z in _build_probe_points_mm(mapping)).encode('ascii')


def prepare_remote_job(
    *,
    bundle_dir: Path,
    stage: str,
    run_dir: Path,
    mesh_tol_mm: float = 0.05,
    t_shell_mm: float = 1.5,
    template: str = '',
    server_url: str = '',
    token: str = '',
    schema_file: Path | None = None,
    expected_provenance_sha256: str = '',
    expected_template_sha256: str = '',
    allow_screening: bool = False,
    schema_doc=None,
    persist_receipt=True,
    cancel=None,
    allow_tailscale_http=False,
) -> dict[str, Any]:
    """Verify a sealed Route 2 bundle, bind it to the workstation schema, and stage inputs in run_dir."""
    if stage not in ('implicit', 'phase', 'shell', 'phase_ntop', 'shell_ntop'):
        raise ValueError(f'stage must be implicit, phase, shell, phase_ntop, or shell_ntop, got {stage!r}')
    is_ntop_only = stage.endswith('_ntop')
    if not is_ntop_only and not (math.isfinite(mesh_tol_mm) and mesh_tol_mm > 0):
        raise ValueError(f'mesh_tol_mm must be positive finite, got {mesh_tol_mm!r}')

    verified = verify_sealed_v2_bundle(bundle_dir, expected_provenance_sha256=expected_provenance_sha256, cancel=cancel)
    _assert_remote_delivery_eligible(verified)
    mapping = verified['mapping']
    qc_coverage = (mapping.get('qc') or {}).get('coverage')
    if qc_coverage != 'full_voxel':
        if not (allow_screening and stage in ('phase', 'phase_ntop') and qc_coverage == 'screening'):
            raise ValueError(
                f'Bundle QC coverage is {qc_coverage!r}; full_voxel QC is required for stage={stage!r} '
                '(pass --allow-screening only for stage=phase/phase_ntop with coverage=screening)'
            )
    domain_mm = [float(v) for v in mapping['domain_mm']]
    topology = str(mapping['tpms']['topology'])

    if stage == 'implicit' and 'tpms_implicit.csv' not in verified['ordered_names']:
        raise ValueError('stage=implicit requires a 15-file bundle containing tpms_implicit.csv')

    resolved_template = _resolve_stage_template(stage, topology, template)

    if schema_doc is not None:
        if schema_file is not None or server_url:
            raise ValueError('Ambiguous schema source')
    elif schema_file is not None:
        schema_doc = _bounded_json(schema_file)
    elif server_url:
        validate_origin(server_url, allow_tailscale_http=allow_tailscale_http, loopback=True)
        st, body = _http_request(
            f'{server_url.rstrip("/")}/v1/templates/{quote(resolved_template, safe="")}/schema',
            token=token,
            timeout_s=120, allow_tailscale_http=allow_tailscale_http,
        )
        if st == HTTPStatus.SERVICE_UNAVAILABLE:
            raise RuntimeError('Remote nTop engine is busy (HTTP 503); retry schema query shortly')
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Schema query failed (HTTP {st}): {body.decode("utf-8", errors="replace")}')
        schema_doc = read_json(body)
    else:
        raise ValueError('Supply either --server or --schema-file to prepare inputs')

    inputs_doc, eta_mm, port_boxes = derive_inputs(mapping, stage, schema_doc, resolved_template,
                                                   expected_template_sha256, t_shell_mm, mesh_tol_mm)
    actual_tpl_sha = schema_doc['template_sha256'].lower()
    filled_inputs = inputs_doc['inputs']
    run_root = run_dir.resolve()
    if run_root.exists() and any(run_root.iterdir()):
        raise ValueError(f'run_dir must be empty or not yet exist: {run_root}')
    upload_dir = run_root / 'upload'
    upload_dir.mkdir(parents=True, exist_ok=True)

    # Pin expected bytes/digests from the already-verified sealed manifest before staging copies.
    expected_bundle_members: dict[str, tuple[int, str]] = {
        str(rec['name']): (int(rec['bytes']), str(rec['sha256']).lower())
        for rec in verified['mapping']['files']
    }
    expected_bundle_members['ntop_mapping.json'] = (
        (verified['bundle_dir'] / 'ntop_mapping.json').stat().st_size,
        verified['mapping_sha256'].lower(),
    )
    expected_bundle_members['provenance.json'] = (
        (verified['bundle_dir'] / 'provenance.json').stat().st_size,
        verified['provenance_sha256'].lower(),
    )

    for rel_name in verified['ordered_names']:
        checkpoint(cancel)
        shutil.copy2(verified['bundle_dir'] / rel_name, upload_dir / rel_name)

    probe_bytes = probe_bytes_for(mapping)
    probe_sha = hashlib.sha256(probe_bytes).hexdigest()
    (upload_dir / 'job_probes.csv').write_bytes(probe_bytes)
    expected_bundle_members['job_probes.csv'] = (len(probe_bytes), probe_sha)

    # Verify every staged file matches the verified source manifest (prevents post-copy tampering).
    staged_names = sorted(
        p.relative_to(upload_dir).as_posix()
        for p in upload_dir.rglob('*')
        if p.is_file() or p.is_symlink()
    )
    if staged_names != sorted(expected_bundle_members):
        raise ValueError(f'Staged upload files {staged_names!r} do not match expected manifest')
    upload_manifest: list[dict[str, Any]] = []
    for rel_name in staged_names:
        staged_file = upload_dir / rel_name
        if staged_file.is_symlink() or not staged_file.is_file():
            raise ValueError(f'Staged upload entry {rel_name!r} must be a regular file')
        exp_bytes, exp_sha = expected_bundle_members[rel_name]
        act_bytes = staged_file.stat().st_size
        act_sha = _sha256_file(staged_file)
        if act_bytes != exp_bytes or not hmac.compare_digest(act_sha, exp_sha):
            raise ValueError(
                f'Staged upload file {rel_name!r} diverged from verified source '
                f'({act_bytes}B/{act_sha} != {exp_bytes}B/{exp_sha})'
            )
        upload_manifest.append({'name': rel_name, 'bytes': act_bytes, 'sha256': act_sha})

    # Verify every referenced {{INPUT_DIR}} file exists inside upload_dir.
    for entry in filled_inputs:
        val = entry.get('value')
        if isinstance(val, str) and val.startswith('{{INPUT_DIR}}/'):
            rel = val.removeprefix('{{INPUT_DIR}}/')
            if rel not in expected_bundle_members:
                raise ValueError(f'Referenced input file missing from upload staging: {rel!r}')

    inputs_bytes = (json.dumps(inputs_doc, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    inputs_path = run_root / 'inputs.json'
    inputs_path.write_bytes(inputs_bytes)
    required_outputs = _required_outputs_for_stage(stage, resolved_template)

    receipt = {
        'protocol': PROTOCOL_VERSION,
        'prepared_utc': _utc_now(),
        'stage': stage,
        'topology': topology,
        'template': resolved_template,
        'template_sha256': actual_tpl_sha,
        'save_notebook': is_ntop_only,
        'bundle_dir': str(verified['bundle_dir']),
        'mapping_sha256': verified['mapping_sha256'],
        'provenance_sha256': verified['provenance_sha256'],
        'phase_plan_sha256': mapping['phase']['phase_plan_sha256'],
        'phase_plan_sha256_note': 'Verified consistent between ntop_mapping.json and provenance.json',
        'domain_mm': domain_mm,
        'mesh_tol_mm': None if is_ntop_only else float(mesh_tol_mm),
        't_shell_mm': float(t_shell_mm) if stage in ('shell', 'shell_ntop') else None,
        'eta_mm': eta_mm,
        'port_boxes_mm': port_boxes,
        'probe_count': len(mapping['formula']['probes']),
        'required_outputs': required_outputs,
        'inputs_json': str(inputs_path),
        'inputs_sha256': hashlib.sha256(inputs_bytes).hexdigest(),
        'upload_dir': str(upload_dir),
        'upload_manifest': upload_manifest,
    }
    receipt_path = run_root / 'build_receipt.json'
    if persist_receipt:
        receipt_path.write_bytes((json.dumps(receipt, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return receipt


def verify_preparation(receipt, *, expected_provenance_sha256='', schema_doc=None, cancel=None):
    """Rebuild the inputs and upload manifest from the original sealed package."""
    if receipt.get('protocol') != PROTOCOL_VERSION:
        raise ValueError('Invalid receipt protocol')
    stage = receipt['stage']
    template = receipt['template']
    sha = receipt['template_sha256']
    if stage not in _EXACT_INPUTS_BY_STAGE or not _is_sha256_hex(sha):
        raise ValueError('Invalid stage or template_sha256')
    if (receipt.get('required_outputs') != _required_outputs_for_stage(stage, template)
            or receipt.get('save_notebook') is not stage.endswith('_ntop')):
        raise ValueError('Inconsistent required_outputs or save_notebook')
    anchor = expected_provenance_sha256 or receipt['provenance_sha256']
    if not _is_sha256_hex(anchor) or receipt['provenance_sha256'] != anchor:
        raise ValueError('Invalid preparation anchor')
    verified = verify_sealed_v2_bundle(Path(receipt['bundle_dir']), expected_provenance_sha256=anchor, cancel=cancel)
    _assert_remote_delivery_eligible(verified)
    mapping = verified['mapping']
    topology = mapping['tpms']['topology']
    if (_resolve_stage_template(stage, topology, template) != template or topology != receipt['topology']
            or receipt['mapping_sha256'] != verified['mapping_sha256']
            or mapping['phase']['phase_plan_sha256'] != receipt['phase_plan_sha256']
            or receipt['domain_mm'] != mapping['domain_mm']
            or receipt['probe_count'] != len(mapping['formula']['probes'])):
        raise ValueError('Invalid receipt metadata')
    raw = Path(receipt['inputs_json']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != receipt['inputs_sha256']:
        raise ValueError('Invalid prepared inputs.json digest')
    inputs = read_json(raw)
    if schema_doc is None:
        schema_doc = {'exit_code': 0, 'template': template, 'template_sha256': sha, 'input_template': inputs}
    shell = stage in ('shell', 'shell_ntop')
    if not shell and receipt['t_shell_mm'] is not None:
        raise ValueError('Unexpected shell thickness')
    thickness = _positive(receipt['t_shell_mm']) if shell else None
    mesh_tol = 0.05 if stage.endswith('_ntop') else _positive(receipt['mesh_tol_mm'])
    expected, eta, boxes = derive_inputs(mapping, stage, schema_doc, template, sha, thickness, mesh_tol)
    if receipt['eta_mm'] != eta or receipt['port_boxes_mm'] != boxes:
        raise ValueError('Inconsistent port box geometry')
    if _canonical_json_sha256(inputs) != _canonical_json_sha256(expected):
        for got, want in zip(inputs['inputs'], expected['inputs']):
            if got != want:
                label = 'port box' if want['name'] in _POINT_KEYS else want['name']
                raise ValueError(f'Unexpected {label} input')
        raise ValueError('Invalid prepared inputs')
    probes = probe_bytes_for(mapping)
    members = [*verified['provenance']['files'],
               {'name': 'provenance.json', 'bytes': (verified['bundle_dir'] / 'provenance.json').stat().st_size,
                'sha256': anchor},
               {'name': 'job_probes.csv', 'bytes': len(probes), 'sha256': hashlib.sha256(probes).hexdigest()}]
    upload = Path(receipt['upload_dir'])
    if (not _ordinary(upload, directory=True) or receipt['upload_manifest'] != sorted(members, key=lambda m: m['name'])
            or collect_manifest(upload) != receipt['upload_manifest']):
        raise ValueError('Upload changed since prepare')
    return {**verified, 'inputs': expected, 'inputs_bytes': raw, 'job_probes': probes}


def _resolve_token(arg_token: str) -> str:
    token = arg_token or os.environ.get('TM1_NTOP_TOKEN', '')
    if not token:
        raise SystemExit('Missing token: pass --token or set TM1_NTOP_TOKEN')
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Remote nTopCL HTTP bridge server and client.')
    sub = parser.add_subparsers(dest='cmd', required=True)

    sub.add_parser('init-token', help='Generate a random 32-byte hex bearer token')

    p_srv = sub.add_parser('serve', help='Run the workstation nTopCL HTTP bridge')
    p_srv.add_argument('--host', default='127.0.0.1', help='Bind address (use workstation Tailscale IP)')
    p_srv.add_argument('--port', type=int, default=DEFAULT_PORT)
    p_srv.add_argument('--templates-dir', type=Path, required=True, help='Whitelist directory of .ntop templates')
    p_srv.add_argument('--work-dir', type=Path, required=True, help='Temporary job storage directory')
    p_srv.add_argument('--ntopcl', default='ntopcl', help='Path or command name of ntopcl.exe')
    p_srv.add_argument('--token', default='', help='Shared bearer token (or TM1_NTOP_TOKEN env var)')
    p_srv.add_argument('--timeout-s', type=int, default=DEFAULT_TIMEOUT_S)
    p_srv.add_argument('--keep-jobs', type=int, default=DEFAULT_KEEP_JOBS)

    p_health = sub.add_parser('health', help='Query remote bridge health')
    p_health.add_argument('--server', required=True, help='Bridge base URL, use an approved HTTPS origin')

    p_tpl = sub.add_parser('templates', help='List whitelisted templates on remote bridge')
    p_tpl.add_argument('--server', required=True)
    p_tpl.add_argument('--token', default='')

    p_sch = sub.add_parser('schema', help='Run remote ntopcl -t to inspect template input/output JSON')
    p_sch.add_argument('--server', required=True)
    p_sch.add_argument('--template', required=True)
    p_sch.add_argument('--token', default='')

    p_prep = sub.add_parser('prepare', help='Verify a sealed Route 2 bundle and generate inputs.json + upload staging')
    p_prep.add_argument('--bundle-dir', type=Path, required=True)
    p_prep.add_argument('--stage', choices=('implicit', 'phase', 'shell', 'phase_ntop', 'shell_ntop'), required=True)
    p_prep.add_argument('--run-dir', type=Path, required=True)
    p_prep.add_argument('--mesh-tol-mm', type=float, default=0.05)
    p_prep.add_argument('--shell-mm', type=float, default=1.5)
    p_prep.add_argument('--template', default='')
    p_prep.add_argument('--server', default='')
    p_prep.add_argument('--schema-file', type=Path, default=None)
    p_prep.add_argument('--provenance-sha256', default='')
    p_prep.add_argument('--template-sha256', default='')
    p_prep.add_argument('--allow-screening', action='store_true', help='Allow screening-only QC bundle for phase preview')
    p_prep.add_argument('--token', default='')

    p_sub = sub.add_parser('submit', help='Submit a bundle to remote bridge and download outputs')
    p_sub.add_argument('--server', required=True)
    p_sub.add_argument('--receipt', type=Path, default=None, help='Prepared build_receipt.json binding template sha256, inputs, upload manifest, and required outputs')
    p_sub.add_argument('--template', default='')
    p_sub.add_argument('--template-sha256', default='')
    p_sub.add_argument('--inputs', type=Path, default=None, help='JSON file with nTopCL inputs (supports {{INPUT_DIR}} / {{OUTPUT_DIR}})')
    p_sub.add_argument('--bundle-dir', type=Path, default=None, help='Optional CSV/export directory to upload')
    p_sub.add_argument('--out-dir', type=Path, default=None, help='Local directory to extract returned artifacts')
    p_sub.add_argument('--save-notebook', action='store_true', help='Ask nTopCL to save and return the rebuilt .ntop file')
    p_sub.add_argument('--timeout-s', type=int, default=DEFAULT_TIMEOUT_S)
    p_sub.add_argument('--token', default='')

    p_fetch = sub.add_parser('fetch-file', help='Download one named output file from a completed remote job')
    p_fetch.add_argument('--server', required=True)
    p_fetch.add_argument('--job-id', required=True)
    p_fetch.add_argument('--file', required=True, help='Output filename, e.g. probe_values.csv or tpms_shelled_gyroid_ntop.ntop')
    p_fetch.add_argument('--out', type=Path, required=True, help='Local destination file path')
    p_fetch.add_argument('--timeout-s', type=int, default=120)
    p_fetch.add_argument('--token', default='')

    p_can = sub.add_parser('cancel', help='Cancel a queued or running remote job')
    p_can.add_argument('--server', required=True)
    p_can.add_argument('--job-id', required=True)
    p_can.add_argument('--token', default='')

    for client in (p_health, p_tpl, p_sch, p_prep, p_sub, p_fetch, p_can):
        client.add_argument('--allow-tailscale-http', action='store_true', help='Allow a verified Tailscale IPv4 route')
    args = parser.parse_args(argv)
    if getattr(args, 'server', ''):
        validate_origin(args.server, allow_tailscale_http=args.allow_tailscale_http, loopback=True)
    if args.cmd == 'init-token':
        print(secrets.token_hex(32))
        return 0

    if args.cmd == 'serve':
        token = _resolve_token(args.token)
        runtime = BridgeRuntime(
            ntopcl_exe=args.ntopcl,
            templates_dir=args.templates_dir,
            work_dir=args.work_dir,
            token=token,
            timeout_s=args.timeout_s,
            keep_jobs=args.keep_jobs,
        )
        server = _BridgeHTTPServer((args.host, args.port), runtime)
        print(
            f'TM1 nTop bridge ({PROTOCOL_VERSION}) listening on port {server.server_address[1]}',
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            server.server_close()
            runtime.close()
        return 0

    opts = {'allow_tailscale_http': True} if args.allow_tailscale_http else {}
    if args.cmd == 'health':
        status, body = _http_request(f'{args.server.rstrip("/")}/health', timeout_s=15, **opts)
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    if args.cmd == 'prepare':
        prep_token = args.token or os.environ.get('TM1_NTOP_TOKEN', '')
        if args.server and not args.schema_file and not prep_token:
            raise SystemExit('Missing token for --server schema lookup: pass --token or set TM1_NTOP_TOKEN')
        receipt = prepare_remote_job(
            bundle_dir=args.bundle_dir,
            stage=args.stage,
            run_dir=args.run_dir,
            mesh_tol_mm=args.mesh_tol_mm,
            t_shell_mm=args.shell_mm,
            template=args.template,
            server_url=args.server,
            token=prep_token, **opts,
            schema_file=args.schema_file,
            expected_provenance_sha256=args.provenance_sha256,
            expected_template_sha256=args.template_sha256,
            allow_screening=args.allow_screening,
        )
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    token = _resolve_token(args.token)
    base = args.server.rstrip('/')

    if args.cmd == 'templates':
        status, body = _http_request(f'{base}/v1/templates', token=token, timeout_s=15, **opts)
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    if args.cmd == 'schema':
        status, body = _http_request(
            f'{base}/v1/templates/{quote(args.template, safe="")}/schema',
            token=token,
            timeout_s=120, **opts,
        )
        if status == HTTPStatus.SERVICE_UNAVAILABLE:
            print('Remote nTop engine is busy (HTTP 503); retry schema query shortly.', file=sys.stderr)
            return 1
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    if args.cmd == 'fetch-file':
        saved = fetch_remote_output_file(
            base, token=token, job_id=args.job_id, filename=args.file, dest_path=args.out, timeout_s=args.timeout_s, **opts
        )
        print(json.dumps({'saved': str(saved), 'bytes': saved.stat().st_size, 'sha256': _sha256_file(saved)}, indent=2))
        return 0

    if args.cmd == 'cancel':
        status, body = _http_request(
            f'{base}/v1/jobs/{quote(args.job_id, safe="")}/cancel',
            method='POST',
            token=token,
            timeout_s=30, **opts,
        )
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    save_notebook_flag = bool(args.save_notebook)
    if args.receipt is not None:
        rec_doc = _bounded_json(args.receipt)
        try:
            prepared = verify_preparation(rec_doc)
        except (KeyError, TypeError, ValueError) as exc:
            if 'changed since prepare' in str(exc):
                raise
            raise SystemExit(str(exc)) from None
        template_name = rec_doc['template']
        expected_tpl_sha = rec_doc['template_sha256']
        inputs_payload = prepared['inputs']
        bundle_dir = Path(rec_doc['upload_dir'])
        required_outputs = rec_doc['required_outputs']
        upload_manifest = rec_doc['upload_manifest']
        save_notebook_flag |= rec_doc['save_notebook']
        require_output_json = True
    else:
        if not args.template or args.inputs is None:
            raise SystemExit('submit requires either --receipt or both --template and --inputs')
        template_name = args.template
        expected_tpl_sha = args.template_sha256
        inputs_payload = json.loads(args.inputs.read_text(encoding='utf-8'))
        bundle_dir = args.bundle_dir
        upload_manifest = None
        required_outputs = []
        require_output_json = False

    result = submit_remote_build(
        base,
        token=token,
        template=template_name,
        inputs_payload=inputs_payload,
        bundle_dir=bundle_dir,
        output_dir=args.out_dir,
        save_notebook=save_notebook_flag,
        timeout_s=args.timeout_s,
        expected_template_sha256=expected_tpl_sha,
        upload_manifest=upload_manifest,
        required_outputs=required_outputs,
        require_output_json=require_output_json, **opts,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('state') == 'completed' else 1


if __name__ == '__main__':
    sys.exit(main())
