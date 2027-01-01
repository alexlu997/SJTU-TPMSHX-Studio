from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from contextlib import contextmanager, ExitStack
from dataclasses import fields
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from threading import Event, Lock
from types import SimpleNamespace
from time import monotonic
from typing import Any
from uuid import uuid4

from tm1.applications.protocol.framing import MAX_FRAME, ProtocolError, decode_json, encode
from tm1.applications.worker.case_config import decode_archived, decode_desktop_config, require_executable
from tm1.applications.worker.compute_settings import (
    MAX_THREADS, POLICY_VERSION, available_threads, freeze_compute, valid_meta,
)
from tm1.applications.worker.job_store import TERMINAL, compact, publish, terminal_digest, utc_now
from tm1.applications.worker.nu_policy import is_nu_only_applicability
from tm1.file_io.output_lock import LockBusy, hold_lock

SCHEMA_VERSION = 1
RECORD_FORMAT = 'tm1.history-record/2'
LEGACY_FORMAT = 'tm1.history-record/1'
VISIBILITY_FORMAT = 'tm1.history-visibility/1'
FINGERPRINT_FORMAT = 'tm1.build-fingerprint/1'
MAX_META_FILE_BYTES = 16 * 1024 * 1024
MAX_AUTHORIZED_SNAPSHOTS = 16
FIELD_PIN_SECONDS = 2.0
MAX_LABEL_LEN = 200
MAX_PAGE_LIMIT = 100
DEFAULT_PAGE_LIMIT = 30
DESKTOP_CHECKPOINT_INTERVAL_S = 60

_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
_HEX64_RE = re.compile(r'^[0-9a-f]{64}$')
_SESSION_RE = re.compile(r'^[0-9a-f-]{8,64}-[0-9]+$')
_FILE_ATTRIBUTE_DIRECTORY = 0x0010
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_FRAME_ID_MARGIN_BYTES = 4096
_SEAL_ERRORS = (ProtocolError, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RuntimeError)
_OUTPUT_DIGESTS = ('result_sha256', 'metrics_sha256', 'run_sha256')
_PENDING_SEALS = '''CREATE TABLE IF NOT EXISTS pending_seals (
    job_id TEXT PRIMARY KEY,
    terminal_sha256 TEXT NOT NULL,
    summary_json TEXT NOT NULL
)'''

if os.name == 'nt':
    import ctypes.wintypes as _wt

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ('dwFileAttributes', _wt.DWORD),
            ('ftCreationTime', _wt.FILETIME),
            ('ftLastAccessTime', _wt.FILETIME),
            ('ftLastWriteTime', _wt.FILETIME),
            ('dwVolumeSerialNumber', _wt.DWORD),
            ('nFileSizeHigh', _wt.DWORD),
            ('nFileSizeLow', _wt.DWORD),
            ('nNumberOfLinks', _wt.DWORD),
            ('nFileIndexHigh', _wt.DWORD),
            ('nFileIndexLow', _wt.DWORD),
        ]

    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _CreateFileW = _k32.CreateFileW
    _CreateFileW.argtypes = [_wt.LPCWSTR, _wt.DWORD, _wt.DWORD, ctypes.c_void_p, _wt.DWORD, _wt.DWORD, _wt.HANDLE]
    _CreateFileW.restype = _wt.HANDLE
    _CloseHandle = _k32.CloseHandle
    _CloseHandle.argtypes = [_wt.HANDLE]
    _CloseHandle.restype = _wt.BOOL
    _GetFileInformationByHandle = _k32.GetFileInformationByHandle
    _GetFileInformationByHandle.argtypes = [_wt.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    _GetFileInformationByHandle.restype = _wt.BOOL
    _GetFinalPathNameByHandleW = _k32.GetFinalPathNameByHandleW
    _GetFinalPathNameByHandleW.argtypes = [_wt.HANDLE, _wt.LPWSTR, _wt.DWORD, _wt.DWORD]
    _GetFinalPathNameByHandleW.restype = _wt.DWORD
    _INVALID_HANDLE_VALUE = _wt.HANDLE(-1).value
    _GENERIC_READ = 0x80000000
    _FILE_READ_ATTRIBUTES = 0x0080
    _SYNCHRONIZE = 0x00100000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


def history_thread_list(service):
    from tm1.applications.worker.thread_index import list_threads

    return list_threads(service.history.root, service.history._root_final_path)


def _win_final_path(handle: Any) -> str:
    size = 512
    while True:
        buf = ctypes.create_unicode_buffer(size)
        n = _GetFinalPathNameByHandleW(handle, buf, size, 0)
        if n == 0:
            err = ctypes.get_last_error()
            raise OSError(err, f'GetFinalPathNameByHandleW failed (winerr={err})')
        if n < size:
            return buf.value[:n]
        size = n + 1


def _win_pin_directory(path: Path, job_id: str | None = None) -> tuple[Any, str]:
    details = {'job_id': job_id} if job_id else {}
    handle = _CreateFileW(
        str(path),
        _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (2, 3):
            raise ProtocolError(-32000, 'history.missing', f'Workspace directory is missing: {path.name}.', **details)
        extra = dict(details, transient=True, winerr=err) if err in (32, 33) else details
        raise ProtocolError(
            -32000, 'history.path_invalid',
            f'Cannot pin workspace directory {path.name} (winerr={err}).',
            **extra,
        )
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _GetFileInformationByHandle(handle, ctypes.byref(info)):
            err = ctypes.get_last_error()
            raise ProtocolError(-32000, 'history.path_invalid', f'Directory inspection failed (winerr={err}).', **details)
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ProtocolError(-32000, 'history.path_invalid', f'Symlink or reparse point rejected: {path.name}.', **details)
        if not (info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY):
            raise ProtocolError(-32000, 'history.path_invalid', f'Expected directory: {path.name}.', **details)
        final_path = _win_final_path(handle)
        return handle, final_path
    except Exception:
        _CloseHandle(handle)
        raise


def _win_pin_file(path: Path, job_id: str | None = None) -> tuple[Any, str]:
    details = {'job_id': job_id} if job_id else {}
    handle = _CreateFileW(
        str(path),
        _GENERIC_READ,
        _FILE_SHARE_READ,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (2, 3):
            raise ProtocolError(-32000, 'history.missing', f'Archive file is missing: {path.name}.', **details)
        extra = dict(details, transient=True, winerr=err) if err in (32, 33) else details
        raise ProtocolError(
            -32000, 'history.path_invalid',
            f'Cannot pin archive file {path.name} (winerr={err}).',
            **extra,
        )
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _GetFileInformationByHandle(handle, ctypes.byref(info)):
            err = ctypes.get_last_error()
            raise ProtocolError(-32000, 'history.path_invalid', f'File inspection failed (winerr={err}).', **details)
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ProtocolError(-32000, 'history.path_invalid', f'Symlink or reparse point rejected: {path.name}.', **details)
        if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
            raise ProtocolError(-32000, 'history.path_invalid', f'Expected regular file: {path.name}.', **details)
        if info.nNumberOfLinks != 1:
            raise ProtocolError(-32000, 'history.path_invalid', f'Hardlinked file rejected: {path.name}.', **details)
        final_path = _win_final_path(handle)
        return handle, final_path
    except Exception:
        _CloseHandle(handle)
        raise


def _resolve_root_final_path(root: Path) -> str:
    if os.name == 'nt':
        handle, final_path = _win_pin_directory(root)
        _CloseHandle(handle)
        return final_path
    return str(root.resolve())


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, 'st_file_attributes', 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _ensure_local_subtree(root: Path, target: Path, *, allow_missing_tail: bool = False) -> Path:
    """Verify every path component from root down to target is local, non-reparse, and contained."""
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise ProtocolError(-32000, 'history.path_invalid', 'Path escapes desktop workspace.') from exc
    if _is_reparse_or_symlink(root):
        raise ProtocolError(-32000, 'history.path_invalid', 'Workspace root cannot be a symlink or reparse point.')
    cur = root
    missing = False
    for part in rel.parts:
        if part in ('', '.', '..') or ':' in part or '\x00' in part:
            raise ProtocolError(-32000, 'history.path_invalid', 'Unsafe path component in workspace.')
        cur = cur / part
        if missing:
            continue
        try:
            st = os.lstat(cur)
        except FileNotFoundError as exc:
            if allow_missing_tail:
                missing = True
                continue
            raise ProtocolError(-32000, 'history.missing', f'Expected workspace entry is missing: {part}.') from exc
        if stat.S_ISLNK(st.st_mode) or (getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
            raise ProtocolError(-32000, 'history.path_invalid', f'Symlink or reparse point rejected: {part}.')
    return cur


def _require_uuid(value: Any, path: str) -> str:
    if type(value) is not str or _UUID_RE.fullmatch(value) is None:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{path}: expected lowercase UUID', path=path)
    return value


def _require_session_id(value: Any, path: str = 'session_id') -> str:
    if type(value) is not str or _SESSION_RE.fullmatch(value) is None:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{path}: invalid session identifier', path=path)
    return value


def _require_pos_int(value: Any, path: str, *, max_value: int | None = None) -> int:
    if type(value) is not int or value < 1 or (max_value is not None and value > max_value):
        raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{path}: expected positive integer', path=path)
    return value


def _require_local_regular_file(root: Path, path: Path) -> os.stat_result:
    _ensure_local_subtree(root, path)
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ProtocolError(-32000, 'history.missing', f'Expected file is missing: {path.name}.') from exc
    if not stat.S_ISREG(st.st_mode):
        raise ProtocolError(-32000, 'history.invalid', f'Expected regular file: {path.name}.')
    if st.st_nlink != 1:
        raise ProtocolError(-32000, 'history.path_invalid', f'Hardlinked file rejected: {path.name}.')
    return st


def _read_bounded_json(root: Path, path: Path) -> Any:
    st = _require_local_regular_file(root, path)
    if st.st_size > MAX_META_FILE_BYTES:
        raise ProtocolError(-32000, 'history.invalid', 'Metadata file exceeds size limit.')
    try:
        return decode_json(path.read_bytes())
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ProtocolError(-32000, 'history.invalid', f'Invalid JSON metadata in {path.name}: {exc}') from exc


def _sha256_file_raw(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _sha256_file(root: Path, path: Path) -> str:
    _require_local_regular_file(root, path)
    return _sha256_file_raw(path)


def _optional_record(root, path):
    """Only an absent file has no evidence. Propagate sharing and format errors."""
    try:
        record = _read_bounded_json(root, path)
    except ProtocolError as exc:
        if exc.data['code'] == 'history.missing':
            return None
        raise
    if not isinstance(record, dict):
        raise ProtocolError(-32000, 'history.invalid', '无效的终态记录。')
    return record


def _merge_visibility(root_job_id: str, *candidates: tuple[bool, int] | None) -> tuple[bool, int]:
    """Merge visibility evidence from DB, pending intents, and disk; reject same-version conflicts."""
    by_version: dict[int, bool] = {}
    for item in candidates:
        if item is None:
            continue
        hidden, ver = item
        if ver in by_version and by_version[ver] != hidden:
            raise ProtocolError(
                -32000, 'history.visibility_corrupt',
                f'Conflicting visibility flags at row_version {ver} for {root_job_id}.',
                root_job_id=root_job_id,
            )
        by_version[ver] = hidden
    if not by_version:
        return (False, 1)
    max_ver = max(by_version)
    return (by_version[max_ver], max_ver)


def _read_visibility_file(root: Path, vis_path: Path, expected_root_id: str) -> tuple[bool, int] | None:
    """Validate and parse visibility.json; return None only when absent."""
    if _is_reparse_or_symlink(vis_path):
        raise ProtocolError(
            -32000, 'history.visibility_corrupt',
            f'Visibility file is a symlink or reparse point for {expected_root_id}.',
            root_job_id=expected_root_id,
        )
    if not vis_path.exists():
        return None
    if not vis_path.is_file():
        raise ProtocolError(
            -32000, 'history.visibility_corrupt',
            f'Visibility record is not a regular file for {expected_root_id}.',
            root_job_id=expected_root_id,
        )
    try:
        vdoc = _read_bounded_json(root, vis_path)
    except Exception as exc:
        raise ProtocolError(
            -32000, 'history.visibility_corrupt',
            f'Corrupt visibility record for {expected_root_id}; refusing to expose hidden entries.',
            root_job_id=expected_root_id,
        ) from exc
    if (not isinstance(vdoc, dict)
            or vdoc.get('format') != VISIBILITY_FORMAT
            or vdoc.get('root_job_id') != expected_root_id
            or type(vdoc.get('hidden')) is not bool
            or type(vdoc.get('row_version')) is not int
            or vdoc['row_version'] < 1):
        raise ProtocolError(
            -32000, 'history.visibility_corrupt',
            f'Invalid visibility record for {expected_root_id}; refusing to expose hidden entries.',
            root_job_id=expected_root_id,
        )
    return (vdoc['hidden'], vdoc['row_version'])


def solved_evidence(header, resolved, physics, result_id):
    """Bind the result header to the executed configuration and preflight."""
    from tm1.data_types.portable_data import mutable_data
    from tm1.preprocess.desktop_hx import _digest as config_digest, _verify_seal
    try:
        record = mutable_data(header.metadata['calibration_evidence'])
        _verify_seal(record)
        if (record['stage'] != 'solved' or header.result_id != result_id
                or record['resources_sha256'] != physics['resources_sha256']
                or record['config_sha256'] != config_digest(resolved)
                or record['overall']['evidence_sha256'] != header.metadata['execution_record']['desktop_hx_v1']
                or header.metadata['parameters']['calibration_evidence']['overall']['evidence_sha256'] != physics['evidence_sha256']):
            raise ValueError('execution identity')
        return record
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise ProtocolError(-32000, 'result.invalid', '封存实验标定证据与执行配置不一致。') from exc


def _legacy_co2(header, config):
    """Read fixed factors from the original model and side records only."""
    sides = [s for s in "AB" if config["fluid_" + s]["type"] == "co2"]
    if not sides:
        return None
    note = dict(sides=sides, verified=False)
    model = header.metadata.get("model_metadata", {}).get("co2")
    applied = header.metadata.get("parameters", {}).get("df_application", {})
    keys = ("scale_K", "scale_F", "pressure_multiplier", "nu_multiplier", "nu_floor_multiplier")
    if (not isinstance(model, Mapping) or list(model.get("sides", ())) != sides
            or not isinstance(model.get("application_version"), str)
            or not all(type(model.get(k)) in (float, int) and math.isfinite(model[k]) and model[k] > 0 for k in keys)):
        return note
    for s in sides:
        row = applied.get(s, {})
        if (row.get("scope") != "CO2-user-fixed" or row.get("campaign") != model["application_version"]
                or any(row.get(k) != model[k] for k in ("scale_K", "scale_F"))):
            return note
    return dict(note, verified=True, application_version=model["application_version"],
                **{k: model[k] for k in keys})


def physics_label(config):
    return ('实验标定 · desktop_hx_v1' if config['flags'].get('desktop_hx_v1')
            else '历史原口径 · cfd_smooth')


def _full_request_digest(
    canon_cfg: dict[str, Any],
    canon_res: dict[str, Any],
    clean_source: dict[str, Any],
    *,
    cpu_limit: int,
    checkpoint_interval_s: int,
    compute_meta: dict | None,
    physics=None,
) -> str:
    payload = {
        'kind': 'full',
        'config': canon_cfg,
        'resolved': canon_res,
        'source': clean_source,
        'cpu_limit': int(cpu_limit),
        'checkpoint_interval_s': int(checkpoint_interval_s),
    }
    if physics is not None:
        payload['physics'] = physics
    if compute_meta is not None:
        payload['compute_meta'] = compute_meta
    return _digest(payload)


def _resume_digest(parent, *, cpu_limit, checkpoint_interval_s, compute_meta):
    payload = dict(kind='resume', parent_job_id=parent, cpu_limit=cpu_limit,
                   checkpoint_interval_s=checkpoint_interval_s)
    if compute_meta is not None:
        payload['compute_meta'] = compute_meta
    return _digest(payload)


def _resources(rec):
    keys = ('cpu_limit', 'checkpoint_interval_s', 'compute_meta')
    if isinstance(rec, dict):
        if rec.get('format') == LEGACY_FORMAT and not rec.keys() & set(keys):
            return dict(cpu_limit=1, checkpoint_interval_s=60, compute_meta=None)
        if (rec.get('format') == RECORD_FORMAT and valid_meta(rec.get('compute_meta'))
                and type(rec.get('cpu_limit')) is int and 1 <= rec['cpu_limit'] <= MAX_THREADS
                and type(rec.get('checkpoint_interval_s')) is int
                and 1 <= rec['checkpoint_interval_s'] <= 2**31 - 1):
            return {key: rec[key] for key in keys}
    raise ProtocolError(-32000, 'history.invalid', 'Invalid saved compute resources.')


def _inherited(rec):
    resources = _resources(rec)
    if resources['compute_meta'] is None:
        # A legacy run had a fixed one-thread budget.
        resources['compute_meta'] = dict(mode='manual', policy_version=POLICY_VERSION)
    return resources


@contextmanager
def open_verified_archive_outputs(job_snapshot: dict[str, Any], *, field_read=False):
    """Pin and verify archive outputs in the query thread before reading HDF5 or metrics."""
    arc = job_snapshot.get('_archive')
    job_id = job_snapshot['job_id']
    if arc is None:
        outputs = job_snapshot.get('outputs') or {}
        result_raw, metrics_raw = outputs.get('result'), outputs.get('metrics')
        if not result_raw or not metrics_raw:
            raise ProtocolError(
                -32000, 'result.missing',
                'Completed job is missing registered result or metrics output.',
                job_id=job_id,
            )
        result_path, metrics_path = Path(result_raw), Path(metrics_raw)
        if not result_path.is_file() or not metrics_path.is_file():
            raise ProtocolError(
                -32000, 'result.missing',
                'Registered result or metrics file does not exist.',
                job_id=job_id,
            )
        yield result_path, metrics_path
        return

    revoke = arc['revoke']
    handles: list[Any] = []
    fds: list[int] = []
    try:
        root = Path(arc['root'])
        sid = _require_session_id(arc['session_id'])
        rid = _require_uuid(arc['request_id'], 'request_id')
        dir_chain = [
            root,
            root / 'v1',
            root / 'v1' / 'runs',
            root / 'v1' / 'runs' / sid,
            root / 'v1' / 'runs' / sid / f'run-{rid}',
        ]
        out_dir = dir_chain[-1]
        res_path = out_dir / 'results.h5'
        met_path = out_dir / 'metrics.json'

        if os.name == 'nt':
            prev_final = ''
            expected_root_final = arc['root_final_path']
            for idx, dpath in enumerate(dir_chain):
                dh, final_d = _win_pin_directory(dpath, job_id=job_id)
                handles.append(dh)
                if idx == 0:
                    if os.path.normcase(final_d) != os.path.normcase(expected_root_final):
                        raise ProtocolError(
                            -32000, 'history.path_invalid',
                            'Workspace root redirected after authorization.',
                            job_id=job_id,
                        )
                else:
                    expected_child = prev_final.rstrip('\\') + '\\' + dpath.name
                    if os.path.normcase(final_d) != os.path.normcase(expected_child):
                        raise ProtocolError(
                            -32000, 'history.path_invalid',
                            f'Archive directory redirected: {dpath.name}.',
                            job_id=job_id,
                        )
                prev_final = final_d

            out_final = prev_final.rstrip('\\')
            for fpath, expected_name in ((res_path, 'results.h5'), (met_path, 'metrics.json')):
                fh, final_f = _win_pin_file(fpath, job_id=job_id)
                handles.append(fh)
                if os.path.normcase(final_f) != os.path.normcase(out_final + '\\' + expected_name):
                    raise ProtocolError(
                        -32000, 'history.path_invalid',
                        f'Archive file redirected outside workspace: {expected_name}.',
                        job_id=job_id,
                    )
        else:
            o_nofollow = getattr(os, 'O_NOFOLLOW', 0)
            o_directory = getattr(os, 'O_DIRECTORY', 0)
            for dpath in dir_chain:
                if _is_reparse_or_symlink(dpath):
                    raise ProtocolError(-32000, 'history.path_invalid', f'Symlink rejected: {dpath.name}.', job_id=job_id)
                try:
                    dfd = os.open(dpath, os.O_RDONLY | o_nofollow | o_directory)
                except FileNotFoundError as exc:
                    raise ProtocolError(-32000, 'history.missing', f'Workspace directory missing: {dpath.name}.', job_id=job_id) from exc
                except OSError as exc:
                    raise ProtocolError(-32000, 'history.path_invalid', f'Directory open failed: {dpath.name}.', job_id=job_id) from exc
                fds.append(dfd)
            for fpath in (res_path, met_path):
                if _is_reparse_or_symlink(fpath):
                    raise ProtocolError(-32000, 'history.path_invalid', f'Symlink rejected: {fpath.name}.', job_id=job_id)
                try:
                    ffd = os.open(fpath, os.O_RDONLY | o_nofollow)
                except FileNotFoundError as exc:
                    raise ProtocolError(-32000, 'history.missing', f'Archive file missing: {fpath.name}.', job_id=job_id) from exc
                except OSError as exc:
                    raise ProtocolError(-32000, 'history.path_invalid', f'File open failed: {fpath.name}.', job_id=job_id) from exc
                fds.append(ffd)
                st = os.fstat(ffd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise ProtocolError(-32000, 'history.path_invalid', f'Non-regular or hardlinked file: {fpath.name}.', job_id=job_id)
            if str(root.resolve()) != arc['root_final_path'] or out_dir.resolve() != (root.resolve() / 'v1' / 'runs' / sid / f'run-{rid}'):
                raise ProtocolError(-32000, 'history.path_invalid', 'Archive path redirected outside workspace.', job_id=job_id)

        # Verify sealed archive digests on the pinned files before exposing paths to readers.
        expected_res_sha = arc.get('result_sha256')
        # Both sets of Windows pins must overlap. The new pins protect the
        # reader even if the service revokes the original authorization now.
        reuse = field_read and arc.get('reuse_fields')
        if expected_res_sha and not (reuse and reuse(job_snapshot)) and _sha256_file_raw(res_path) != expected_res_sha:
            raise ProtocolError(
                -32000, 'result.invalid',
                'Saved results.h5 digest disagrees with recorded archive.',
                job_id=job_id,
            )
        expected_met_sha = arc.get('metrics_sha256')
        if expected_met_sha and _sha256_file_raw(met_path) != expected_met_sha:
            raise ProtocolError(
                -32000, 'result.invalid',
                'Saved metrics.json digest disagrees with recorded archive.',
                job_id=job_id,
            )
    except ProtocolError:
        revoke()
        for h in reversed(handles):
            _CloseHandle(h)
        for fd in reversed(fds):
            os.close(fd)
        raise
    except Exception as exc:
        revoke()
        for h in reversed(handles):
            _CloseHandle(h)
        for fd in reversed(fds):
            os.close(fd)
        raise ProtocolError(-32000, 'history.path_invalid', f'Archive output verification failed: {exc}', job_id=job_id) from exc

    try:
        yield res_path, met_path
    finally:
        for h in reversed(handles):
            _CloseHandle(h)
        for fd in reversed(fds):
            os.close(fd)


_CHECKPOINT_FILES = {'checkpoint.h5': 'checkpoint_sha256', 'case.h5': 'case_sha256', 'run.json': 'run_sha256'}
_DIFFERENT = '此暂停点来自另一构建。可用原参数重新计算。'
_MISSING = '检查点或配套文件缺失。恢复文件后可重试。'
_CHANGED = '检查点或配套文件已改变，无法继续原计算。'


def _pin_members(stack: ExitStack, root: Path, final: str, folder: Path, names) -> None:
    """Hold the directory chain and the named regular files until the consumer exits."""
    _ensure_local_subtree(root, folder)
    if os.name == 'nt':
        current = root
        for part in ('', *folder.relative_to(root).parts):
            current = current / part
            final = os.path.join(final, part) if part else final
            handle, actual = _win_pin_directory(current)
            stack.callback(_CloseHandle, handle)
            if os.path.normcase(actual) != os.path.normcase(final):
                raise ProtocolError(-32000, 'history.path_invalid', 'Directory identity changed.')
    for name in names:
        path = folder / name
        _require_local_regular_file(root, path)
        if os.name == 'nt':
            handle, actual = _win_pin_file(path)
            stack.callback(_CloseHandle, handle)
            if os.path.normcase(actual) != os.path.normcase(os.path.join(final, name)):
                raise ProtocolError(-32000, 'history.path_invalid', 'File identity changed.')
        else:
            stack.enter_context(path.open('rb'))


def inlet_summary(config, resolved):
    summary = {}
    for side in 'AB':
        fluid = resolved['fluid_'+side]
        target = config['fluid_'+side]['mass_flow_kg_s']
        summary[side] = dict(T_in_K=fluid['T_in_K'], u_mps=fluid['u_mps'],
                             mass_flow_kg_s=target, control='velocity' if target is None else 'mass')
    return summary


def _digest(value):
    return hashlib.sha256(compact(value).encode('utf-8')).hexdigest()


def _check_output_digests(binding, evidence):
    """Legacy children supply no digests. A partial binding is invalid."""
    if not isinstance(binding, dict) or (
        any(key in binding for key in _OUTPUT_DIGESTS)
        and any(not evidence.get(key) or binding.get(key) != evidence[key] for key in _OUTPUT_DIGESTS)
    ):
        raise ProtocolError(-32000, 'result.invalid', '输出与子进程终态摘要不一致。')


def _result_warnings(header):
    return [{'message': message[:1024]} for message in header.metadata['diagnostics']['warnings_list'] if message][:256]


def _metric_fields(perf):
    """Use one projection for sealing, listing and opening a result."""
    q = perf.metrics['Q']
    design = perf.qualification['design']
    gates = design['requirements']
    if isinstance(q.value, bool):
        raise ValueError('Invalid heat duty')
    fields = dict(q_value=None if q.value is None else float(q.value), q_unit=q.spec.unit, q_status=q.status,
                  design=design['status'], converged=gates['convergence'])
    for key in ('physical', 'applicability'):
        flag = gates[key]
        fields[key] = ('passed' if flag else 'failed') if isinstance(flag, bool) else None
    return fields


# Store only successfully verified digest pairs. Never retain the field arrays.
_verified_pairs = OrderedDict()
_pairs_lock = Lock()


def _verified_outputs(result_path, metrics_path, digests=None, *, reuse=False):
    """Call only after hashing both pinned files. Always recompute for a seal or rebuild."""
    from tm1.data_types.portable_data import mutable_data
    from tm1.file_io.metrics_io import load_metrics
    from tm1.file_io.result_io import load_result, load_result_header
    from tm1.postprocess.api import evaluate

    pair = (digests['result_sha256'], digests['metrics_sha256']) if digests is not None else None
    saved = load_metrics(metrics_path)
    with _pairs_lock:
        known = reuse and pair in _verified_pairs
    if known:
        return load_result_header(result_path, include_model_parameters=False), saved
    result = load_result(result_path)
    actual = evaluate(result)
    if (actual.metrics != saved.metrics or actual.source_result_id != saved.source_result_id
            or any(isinstance(metric.value, bool) for metric in saved.metrics.values())
            or compact(mutable_data(actual.qualification)) != compact(mutable_data(saved.qualification))):
        raise ProtocolError(-32000, 'result.invalid', '封存指标与计算结果不一致。')
    if os.name == 'nt' and pair and all(pair):
        with _pairs_lock:
            _verified_pairs[pair] = None
            if len(_verified_pairs) > 64:
                _verified_pairs.popitem(last=False)
    return result, saved


def verified_archive_metrics(result_path, metrics_path, attempt, entry):
    """Check the index against the pinned outputs before any display or authorization."""
    indexed = _indexed_summary(attempt, entry)
    try:
        header, perf = _verified_outputs(result_path, metrics_path, attempt, reuse=True)
        fields = _metric_fields(perf)
        if (header.result_id != perf.source_result_id or header.result_id != attempt['result_id']
                or header.case_id != attempt['case_id'] or header.run_status['converged'] is not fields['converged']):
            raise ValueError('Inconsistent result identity or convergence')
        _check_summary(fields, indexed)
        return header, perf
    except _SEAL_ERRORS as exc:
        raise ProtocolError(-32000, 'result.invalid', '历史索引、指标与计算结果不一致。') from exc


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('Missing time zone')
    return stamp


def _lifecycle(path, jid, *, sealed_at=None):
    """Read the parent state, bounded warnings and cancellation request."""
    last, warnings, cancellation = {}, [], None
    active_at = None
    with path.open('rb') as events:
        frames = iter(lambda: events.readline(MAX_FRAME + 1), b'')
        for seq, line in enumerate(frames, 1):
            if len(line) > MAX_FRAME or not line.endswith(b'\n'):
                raise ValueError('Incomplete job event')
            event = decode_json(line)
            if event['seq'] != seq or event['job_id'] != jid or last.get('state') in TERMINAL:
                raise ValueError('Invalid job event')
            if event['type'] == 'state':
                last = event['data']
                if sealed_at is not None:
                    times = (event['time_utc'], last.get('started_utc'), last.get('ended_utc'))
                    if any(sealed_at < _timestamp(value) for value in times if value is not None):
                        raise ValueError('Seal precedes the job event')
                    if cancellation and _timestamp(event['time_utc']) < cancellation[1]:
                        raise ValueError('Job event precedes cancellation request')
                if last['state'] in ('submitted', 'running'):
                    active_at = event['time_utc']
            elif event['type'] == 'control' and event['data']['action'] == 'cancel_requested':
                if last.get('state') in ('submitted', 'running') and cancellation is None:
                    requested = _timestamp(event['time_utc'])
                    if requested >= _timestamp(active_at):
                        cancellation = (last['state'], requested)
            elif event['type'] == 'warning' and event['data'].get('message') and len(warnings) < 256:
                warnings.append({'message': str(event['data']['message'])[:1024]})
    return last, warnings, cancellation


def _terminal_summary(outcome, info, now):
    error = outcome.get('error') or {}
    # A recovered child has no parent event list. Fill this gap from result diagnostics.
    warnings = outcome.get('warnings', None if outcome['state'] == 'completed' else [])
    return dict(
        state=outcome['state'], updated_utc=now, warnings=warnings,
        converged=outcome.get('summary', {}).get('converged'),
        error_code=error.get('code'), error_message=error.get('message'),
        nu_only_applicability=info.get('nu_only_applicability') if outcome['state'] == 'completed' else False,
        **{k: info.get(k) for k in (
            'case_id', 'run_id', 'result_id', 'result_sha256', 'metrics_sha256', 'checkpoint_meta',
            'q_value', 'q_unit', 'q_status', 'physical', 'applicability', 'design')},
    )


def _indexed_summary(attempt, entry):
    if entry['current_job_id'] != attempt['job_id'] or entry['state'] != attempt['state']:
        raise ProtocolError(-32000, 'history.invalid', '终态与原索引不一致。')
    converged = entry['converged']
    if isinstance(entry['q_value'], float) and not math.isfinite(entry['q_value']):
        raise ProtocolError(-32000, 'history.invalid', '历史换热量无效。')
    if converged not in (None, 0, 1):
        raise ProtocolError(-32000, 'history.invalid', '收敛标志无效。')
    if attempt['state'] == 'completed' and any(
        attempt[key] is not None for key in ('error_code', 'error_message', 'checkpoint_meta_json')
    ):
        raise ProtocolError(-32000, 'result.invalid', '完成记录与错误或检查点信息冲突。')
    return dict(
        state=attempt['state'], updated_utc=attempt['updated_utc'],
        converged=None if converged is None else bool(converged),
        **({'metrics_sha256': attempt['metrics_sha256']} if attempt['metrics_sha256'] is not None else {}),
        **{k: attempt[k] for k in ('case_id', 'run_id', 'result_id', 'result_sha256')},
        **{k: entry[k] for k in ('q_value', 'q_unit', 'q_status')},
        **{k: entry[k + '_status'] for k in ('physical', 'applicability', 'design')},
    )


def _check_summary(saved, actual, *, partial=False):
    """Fill only gaps in pending evidence. A sealed value must match exactly."""
    for key, value in saved.items():
        if partial and value is None:
            continue
        if key not in actual or compact(value) != compact(actual[key]):
            raise ProtocolError(-32000, 'result.invalid', '结果或指标摘要已改变。')


def _check_existing_seal(saved, actual):
    """An old worker could seal a cancellation while the run record was locked."""
    if actual['state'] == 'cancelled':
        saved = {**saved}
        for key in ('case_id', 'run_id'):
            if saved.get(key) is None and actual[key] is not None:
                saved[key] = actual[key]
    if compact(saved) != compact(actual):
        raise ProtocolError(-32000, 'result.invalid', '历史封存证据已改变。')


def _check_verified_index(attempt, entry, verified, *, pending=False):
    """An interrupted rebuild can leave a complete seal beside a partial legacy index."""
    legacy = attempt['state'] == 'completed' and attempt['metrics_sha256'] is None
    _check_summary(_indexed_summary(attempt, entry), verified, partial=pending or legacy)


def _checkpoint_evidence(folder, hashes=None):
    from tm1.applications.recovery import read_run_checkpoint
    from tm1.data_types.portable_data import mutable_data

    if hashes is None:
        hashes = {key: _sha256_file_raw(folder / name) for name, key in _CHECKPOINT_FILES.items()}
    saved, case, record = read_run_checkpoint(folder / 'checkpoint.h5')
    refs = [{f.name: mutable_data(getattr(ref, f.name)) for f in fields(ref)} for ref in case.model_refs]
    return {
        **hashes, 'case_id': saved.case_id, 'run_id': record['run_id'],
        'state_format': saved.state_format, 'dimension': int(case.grid['dimension']),
        'model_refs': refs, 'config_sha256': _digest(mutable_data(case.config_snapshot)),
        'checkpoint_build': saved.native_state['build'], 'checkpoint_phase': int(saved.native_state['state.phase'][0]),
    }


def desktop_job_digest(record):
    """Bind the private start message to the job that the service accepted."""
    return _digest(record)


def collect_build_fingerprint(args: Any) -> dict[str, Any]:
    """Collect the active engine commit, four native library ABIs/SHA-256s, and solver BUILD_ID."""
    from tm1.cpp_interface import extensions
    from tm1.run_control.module_ports import RunControl, resolve_control

    solver_path = resolve_control(RunControl(
        native_library=getattr(args, 'native_library', None),
        native_table_directory=getattr(args, 'native_table_directory', None),
    )).native_library

    engine = Path(__file__).resolve().parents[4]
    portable = Path(sys.executable).resolve().parent == engine / 'python'
    if portable:
        manifest = decode_json((engine.parent / 'native-hashes.json').read_bytes())
    libraries: list[dict[str, Any]] = []
    solver_build_id: str | None = None
    for name, path in (
        ('geometry', None),
        ('preparation', None),
        ('solver', solver_path),
        ('result', None),
    ):
        loaded = extensions.load(name, path)
        if portable:
            filename = f'_tm1_{name}.pyd'
            expected = engine / 'native' / 'lib' / 'windows-x64' / filename
            actual = manifest[filename]
            if (loaded.path != expected or loaded.sha256 != actual['sha256']
                    or loaded.module.INTERFACE_VERSION != actual['abi']):
                raise RuntimeError(f'Native image mismatch: {name}')
        libraries.append({
            'name': name,
            'abi_version': int(loaded.module.INTERFACE_VERSION),
            'sha256': str(loaded.sha256),
            'source_commit': (loaded.published or {}).get('source_commit'),
        })
        if name == 'solver':
            raw_bid = getattr(loaded.module, 'BUILD_ID', None)
            solver_build_id = str(raw_bid) if raw_bid is not None else None

    engine_commit: str | None = None
    explicit_commit = getattr(args, 'desktop_engine_commit', None)
    if isinstance(explicit_commit, str) and explicit_commit.strip():
        engine_commit = explicit_commit.strip()

    payload = {
        'format': FINGERPRINT_FORMAT,
        'engine_commit': engine_commit,
        'solver_build_id': solver_build_id,
        'libraries': libraries,
    }
    if getattr(args, 'desktop_physics', None) == 'hx-v1':
        from tm1.preprocess.desktop_hx import resources_sha256
        payload.update(desktop_physics='hx-v1', resources_sha256=resources_sha256())
    payload['digest'] = hashlib.sha256(compact(payload).encode('utf-8')).hexdigest()
    return payload


def compare_build_fingerprints(saved: dict[str, Any] | None, current: dict[str, Any]) -> list[str]:
    """Return concrete mismatched fingerprint fields; empty list means exact build match."""
    if not isinstance(saved, dict) or saved.get('format') != FINGERPRINT_FORMAT:
        return ['fingerprint.missing']
    mismatches: list[str] = []
    if saved.get('desktop_physics') != current.get('desktop_physics'):
        mismatches.append('desktop_physics')
    if current.get('desktop_physics') == 'hx-v1':
        from tm1.preprocess.desktop_hx import accepted_resources_sha256
        accepted = accepted_resources_sha256()
        if any(fp.get('resources_sha256') not in accepted for fp in (saved, current)):
            mismatches.append('resources_sha256')
    elif saved.get('resources_sha256') != current.get('resources_sha256'):
        mismatches.append('resources_sha256')
    if not all(isinstance(commit, str) and re.fullmatch(r'[a-f0-9]{40}', commit)
               for commit in (saved.get('engine_commit'), current.get('engine_commit'))):
        mismatches.append('engine_commit.unverified')
    elif saved.get('engine_commit') != current.get('engine_commit'):
        mismatches.append('engine_commit')
    if not saved.get('solver_build_id') or saved.get('solver_build_id') != current.get('solver_build_id'):
        mismatches.append('solver_build_id')
    if not isinstance(saved.get('libraries'), list) or len(saved['libraries']) != 4:
        return mismatches + ['libraries']
    saved_libs = {item.get('name'): item for item in saved['libraries']
                  if isinstance(item, dict) and isinstance(item.get('name'), str)}
    cur_libs = {item['name']: item for item in current['libraries']}
    for name in ('geometry', 'preparation', 'solver', 'result'):
        s_lib, c_lib = saved_libs.get(name), cur_libs.get(name)
        if not s_lib or not c_lib:
            mismatches.append(f'library.{name}.missing')
            continue
        if type(s_lib.get('abi_version')) is not int or s_lib.get('abi_version') != c_lib.get('abi_version'):
            mismatches.append(f'library.{name}.abi')
        if s_lib.get('sha256') != c_lib.get('sha256'):
            mismatches.append(f'library.{name}.sha256')
    return mismatches


def _sanitize_source(raw: Any) -> tuple[dict[str, Any], str]:
    if not isinstance(raw, dict):
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source: expected object', path='params.source')
    kind = raw.get('kind')
    if kind not in ('template', 'file', 'history', 'report', 'study'):
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.kind: invalid source kind', path='params.source.kind')
    label = raw.get('label')
    if type(label) is not str or not label.strip() or len(label) > MAX_LABEL_LEN:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.label: nonempty bounded string required', path='params.source.label')
    clean_label = label.strip()
    ref = ''
    out: dict[str, Any] = {'kind': kind, 'label': clean_label}
    if kind == 'study':
        from .study_protocol import validate
        validate(raw, 'Origin', 'source')
        out = dict(raw)
        ref = raw['pick']['key']['ref']['study_id']
    elif kind == 'report':
        ref = _require_uuid(raw.get('id'), 'params.source.id')
        out['id'] = ref
        extra = set(raw) - {'kind', 'label', 'id'}
        if extra - {'proposal_hash', 'sweep_id', 'sweep_hash', 'point_index'}:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source: unknown report provenance field', path='params.source')
        if 'proposal_hash' in raw:
            ph = raw['proposal_hash']
            if type(ph) is not str or _HEX64_RE.fullmatch(ph) is None:
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.proposal_hash: expected 64-char hex', path='params.source.proposal_hash')
            out['proposal_hash'] = ph
        sweep_keys = {'sweep_id', 'sweep_hash', 'point_index'}
        present_sweep = sweep_keys & set(raw)
        if present_sweep:
            if present_sweep != sweep_keys or 'proposal_hash' not in out:
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source: incomplete sweep provenance', path='params.source')
            sid = _require_uuid(raw['sweep_id'], 'params.source.sweep_id')
            sh = raw['sweep_hash']
            if type(sh) is not str or _HEX64_RE.fullmatch(sh) is None:
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.sweep_hash: expected 64-char hex', path='params.source.sweep_hash')
            pidx = raw['point_index']
            if type(pidx) is not int or not (0 <= pidx < 8):
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.point_index: expected 0..7', path='params.source.point_index')
            out['sweep_id'] = sid
            out['sweep_hash'] = sh
            out['point_index'] = pidx
    elif kind == 'template':
        tid = raw.get('id')
        if type(tid) is not str or not tid or len(tid) > 64:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.id: template id required', path='params.source.id')
        out['id'] = tid
        ref = tid
    elif kind == 'file':
        name = Path(clean_label).name
        if not name or name != clean_label or ':' in name or '/' in name or '\\' in name:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.label: file basename only', path='params.source.label')
        ref = name
        if 'file_sha256' in raw:
            sha = raw['file_sha256']
            if not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha):
                raise ProtocolError(-32602, 'protocol.invalid_arguments', '文件来源摘要无效。')
            out['file_sha256'] = sha
    else:
        parent_num = raw.get('number')
        if type(parent_num) is not int or parent_num < 1:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.source.number: positive integer required', path='params.source.number')
        if 'job_id' in raw or 'config_sha256' in raw:
            out['job_id'] = _require_uuid(raw.get('job_id'), 'params.source.job_id')
            if not isinstance(raw.get('config_sha256'), str) or not _HEX64_RE.fullmatch(raw['config_sha256']):
                raise ProtocolError(-32602, 'protocol.invalid_arguments', '历史来源摘要无效。')
            out['config_sha256'] = raw['config_sha256']
        out['number'] = parent_num
        ref = f'#{parent_num}'
    return out, ref


_SCHEMA_STATEMENTS = (
    '''CREATE TABLE IF NOT EXISTS meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        index_revision INTEGER NOT NULL
    )''',
    'INSERT OR IGNORE INTO meta (id, index_revision) VALUES (1, 1)',
    '''CREATE TABLE IF NOT EXISTS entries (
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        root_job_id TEXT UNIQUE NOT NULL,
        current_job_id TEXT UNIQUE NOT NULL,
        last_paused_job_id TEXT,
        latest_attempt_no INTEGER NOT NULL,
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL,
        label TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        dimension INTEGER NOT NULL,
        topology TEXT NOT NULL,
        fluid_a TEXT NOT NULL,
        fluid_b TEXT NOT NULL,
        actual_shape_json TEXT,
        q_value REAL,
        q_unit TEXT,
        q_status TEXT,
        converged INTEGER,
        physical_status TEXT,
        applicability_status TEXT,
        design_status TEXT,
        state TEXT NOT NULL,
        hidden INTEGER NOT NULL DEFAULT 0,
        row_version INTEGER NOT NULL DEFAULT 1,
        check_status TEXT NOT NULL DEFAULT 'ok',
        check_reason TEXT NOT NULL DEFAULT '',
        build_fingerprint_json TEXT NOT NULL
    )''',
    'CREATE INDEX IF NOT EXISTS idx_entries_hidden_number ON entries(hidden, number DESC)',
    '''CREATE TABLE IF NOT EXISTS attempts (
        job_id TEXT PRIMARY KEY,
        root_job_id TEXT NOT NULL,
        parent_job_id TEXT,
        number INTEGER NOT NULL,
        attempt_no INTEGER NOT NULL,
        request_id TEXT UNIQUE NOT NULL,
        idempotency_key TEXT UNIQUE NOT NULL,
        request_digest TEXT NOT NULL,
        session_id TEXT NOT NULL,
        route TEXT NOT NULL,
        cpu_limit INTEGER NOT NULL,
        checkpoint_interval_s INTEGER NOT NULL,
        state TEXT NOT NULL,
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL,
        case_id TEXT,
        run_id TEXT,
        result_id TEXT,
        result_sha256 TEXT,
        metrics_sha256 TEXT,
        checkpoint_meta_json TEXT,
        build_fingerprint_json TEXT NOT NULL,
        error_code TEXT,
        error_message TEXT,
        UNIQUE(number, attempt_no)
    )''',
    'CREATE INDEX IF NOT EXISTS idx_attempts_state ON attempts(state)',
    'CREATE INDEX IF NOT EXISTS idx_attempts_number ON attempts(number, attempt_no)',
    '''CREATE TABLE IF NOT EXISTS hidden_intents (
        root_job_id TEXT PRIMARY KEY,
        target_hidden INTEGER NOT NULL,
        target_row_version INTEGER NOT NULL,
        created_utc TEXT NOT NULL
    )''',
    f'PRAGMA user_version = {SCHEMA_VERSION}',
)


def _init_schema(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)


class HistoryStore:
    """Single-writer SQLite + per-attempt JSON history store for desktop Worker sessions."""

    def __init__(
        self,
        workspace_root: str | Path,
        session_id: str,
        build_fingerprint: dict[str, Any],
        *,
        lock_held: bool = False,
        allow_rebuild: bool = False,
        hx: bool = False,
    ):
        self.hx = hx
        self.root = Path(workspace_root).resolve()
        self.session_id = _require_session_id(session_id, 'desktop_session')
        self.build_fingerprint = build_fingerprint
        self.v1_dir = self.root / 'v1'
        self.runs_dir = self.v1_dir / 'runs'
        self.db_path = self.v1_dir / 'history.sqlite3'
        self._lock_cm = None
        self._conn: sqlite3.Connection | None = None
        self._resume_pins: dict[str, ExitStack] = {}
        self.job_store = None
        self._opening = {}
        self._field_pins = {}
        self._authorized: OrderedDict[str, dict[str, Any]] = OrderedDict()

        if _is_reparse_or_symlink(self.root):
            raise ProtocolError(-32000, 'history.path_invalid', 'Desktop workspace root cannot be a symlink.')
        self.root.mkdir(parents=True, exist_ok=True)
        self.v1_dir.mkdir(exist_ok=True)
        self.runs_dir.mkdir(exist_ok=True)
        _ensure_local_subtree(self.root, self.runs_dir)
        self._root_final_path = _resolve_root_final_path(self.root)

        if not lock_held:
            lock_path = self.root / 'worker.lock'
            if _is_reparse_or_symlink(lock_path):
                raise ProtocolError(-32000, 'history.path_invalid', 'worker.lock cannot be a symlink.')
            cm = hold_lock(lock_path)
            try:
                cm.__enter__()
            except LockBusy as exc:
                raise ProtocolError(-32000, 'history.busy', 'Another Worker holds this desktop workspace.') from exc
            self._lock_cm = cm
        try:
            try:
                self._conn = self._open_db(self.db_path)
            except ProtocolError as exc:
                # Keep the desktop lock. Permit only explicit recovery of a damaged index.
                if allow_rebuild and exc.data['code'] == 'history.corrupt':
                    return
                raise
            self._replay_hidden_intents()
            self.reconcile_unfinished()
        except Exception:
            self.close()
            raise

    def _open_db(self, path: Path) -> sqlite3.Connection:
        _ensure_local_subtree(self.root, path, allow_missing_tail=True)
        for suffix in ('-journal', '-wal', '-shm'):
            sidecar = path.with_name(path.name + suffix)
            if _is_reparse_or_symlink(sidecar):
                raise ProtocolError(-32000, 'history.path_invalid', f'Symlink database sidecar rejected: {sidecar.name}.')
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(path), isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA journal_mode = DELETE')
            conn.execute('PRAGMA synchronous = FULL')
            conn.execute('PRAGMA foreign_keys = ON')
            version = int(conn.execute('PRAGMA user_version').fetchone()[0])
            if version > SCHEMA_VERSION:
                conn.close()
                conn = None
                raise ProtocolError(
                    -32000, 'history.schema_unsupported',
                    f'History index schema version {version} is newer than supported version {SCHEMA_VERSION}.',
                )
            integrity = conn.execute('PRAGMA quick_check(1)').fetchone()[0]
            if integrity != 'ok':
                conn.close()
                conn = None
                raise ProtocolError(-32000, 'history.corrupt', f'History index integrity check failed: {integrity}.')
            if version == 0:
                conn.execute('BEGIN IMMEDIATE')
                _init_schema(conn)
                conn.execute('COMMIT')
            elif 'metrics_sha256' not in {row['name'] for row in conn.execute('PRAGMA table_info(attempts)')}:
                conn.execute('ALTER TABLE attempts ADD COLUMN metrics_sha256 TEXT')
            conn.execute(_PENDING_SEALS)
            return conn
        except ProtocolError:
            if conn is not None:
                conn.close()
            raise
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                conn.close()
            if getattr(exc, 'sqlite_errorcode', 0) & 255 not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise ProtocolError(-32000, 'history.unavailable', 'Cannot open the history index.') from exc
            raise ProtocolError(-32000, 'history.corrupt', f'History database is corrupted: {exc}.') from exc

    def close(self) -> None:
        while self._resume_pins:
            self._resume_pins.popitem()[1].close()
        self._opening.clear()
        for jid in tuple(self._authorized):
            self._drop_authorization(jid)
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        if self._lock_cm is not None:
            try:
                self._lock_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._lock_cm = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise ProtocolError(-32000, 'history.corrupt', 'Rebuild the history index before continuing.')
        return self._conn

    def _bump_revision(self, conn: sqlite3.Connection) -> int:
        conn.execute('UPDATE meta SET index_revision = index_revision + 1 WHERE id = 1')
        return int(conn.execute('SELECT index_revision FROM meta WHERE id = 1').fetchone()[0])

    def _index_revision(self, conn: sqlite3.Connection) -> int:
        return int(conn.execute('SELECT index_revision FROM meta WHERE id = 1').fetchone()[0])

    def session_dir(self, session_id: str) -> Path:
        sid = _require_session_id(session_id)
        return _ensure_local_subtree(self.root, self.runs_dir / sid, allow_missing_tail=True)

    def job_dir(self, session_id: str, job_id: str) -> Path:
        sid = _require_session_id(session_id)
        jid = _require_uuid(job_id, 'job_id')
        return _ensure_local_subtree(self.root, self.runs_dir / sid / 'jobs' / jid, allow_missing_tail=True)

    def run_output_dir(self, session_id: str, request_id: str) -> Path:
        sid = _require_session_id(session_id)
        rid = _require_uuid(request_id, 'request_id')
        return _ensure_local_subtree(self.root, self.runs_dir / sid / f'run-{rid}', allow_missing_tail=True)

    def _replay_hidden_intents(self) -> None:
        conn = self._db()
        rows = conn.execute('SELECT root_job_id, target_hidden, target_row_version FROM hidden_intents').fetchall()
        if not rows:
            return
        # Phase 1: validate ALL pending intents against DB entries and disk visibility.json
        # BEFORE mutating any file or DB row so same-version conflicts leave all evidence intact.
        plans: list[tuple[str, Path | None, tuple[bool, int] | None, bool, int]] = []
        for row in rows:
            root_id = row['root_job_id']
            entry = conn.execute('SELECT hidden, row_version FROM entries WHERE root_job_id = ?', (root_id,)).fetchone()
            db_vis = (bool(entry['hidden']), int(entry['row_version'])) if entry is not None else None
            intent_vis = (bool(row['target_hidden']), int(row['target_row_version']))
            attempt = conn.execute('SELECT session_id FROM attempts WHERE job_id = ?', (root_id,)).fetchone()
            vis_path: Path | None = None
            file_vis: tuple[bool, int] | None = None
            if attempt is not None:
                vis_path = self.job_dir(attempt['session_id'], root_id) / 'visibility.json'
                file_vis = _read_visibility_file(self.root, vis_path, root_id)
            merged_hidden, merged_ver = _merge_visibility(root_id, db_vis, intent_vis, file_vis)
            plans.append((root_id, vis_path, file_vis, merged_hidden, merged_ver))

        # Phase 2: apply validated visibility plans atomically without overwriting valid newer files.
        for root_id, vis_path, file_vis, merged_hidden, merged_ver in plans:
            if vis_path is not None and vis_path.parent.is_dir() and file_vis != (merged_hidden, merged_ver):
                publish(vis_path, {
                    'format': VISIBILITY_FORMAT,
                    'root_job_id': root_id,
                    'hidden': merged_hidden,
                    'row_version': merged_ver,
                })
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                'UPDATE entries SET hidden = ?, row_version = ?, updated_utc = ? WHERE root_job_id = ?',
                (int(merged_hidden), merged_ver, utc_now(), root_id),
            )
            conn.execute('DELETE FROM hidden_intents WHERE root_job_id = ?', (root_id,))
            self._bump_revision(conn)
            conn.execute('COMMIT')

    def reconcile_unfinished(self) -> None:
        """Retry incomplete seals separately from interrupted calculations."""
        self.retry_pending_seals()
        conn = self._db()
        # Earlier workers inferred interruption when a shared file denied a read.
        inferred = conn.execute(
            """SELECT * FROM attempts WHERE state='interrupted' AND error_code='worker.interrupted'
               AND checkpoint_meta_json IS NULL AND job_id NOT IN (SELECT job_id FROM pending_seals)""",
        ).fetchall()
        for row in inferred:
            self._retry_inferred_interruption(row)
        # Only the pending proof can settle a job if its index state conflicts.
        unfinished = conn.execute(
            """SELECT * FROM attempts WHERE state IN ('pending', 'submitted', 'running', 'lost')
               AND job_id NOT IN (SELECT job_id FROM pending_seals) ORDER BY number, attempt_no""",
        ).fetchall()
        for row in unfinished:
            job_id = row['job_id']
            session_id = row['session_id']
            jdir = self.job_dir(session_id, job_id)
            job_json = jdir / 'job.json'
            if row['state'] == 'pending' and not job_json.is_file():
                self._mark_attempt_terminal(
                    job_id, state='failed', error_code='worker.not_started',
                    error_message='Job reservation ended before job record was published.',
                )
                continue
            # Check child.lock without stealing it.
            lock_path = jdir / 'child.lock'
            if lock_path.is_file() and not _is_reparse_or_symlink(lock_path):
                try:
                    with hold_lock(lock_path):
                        pass
                except LockBusy:
                    self._mark_attempt_state(job_id, 'lost', check_status='verifying', check_reason='child_lock_busy')
                    continue
            try:
                outcome = _optional_record(self.root, jdir / 'terminal.json')
                if outcome is not None and (not isinstance(outcome.get('state'), str) or outcome['state'] not in TERMINAL):
                    raise ProtocolError(-32000, 'history.invalid', '无效的作业终态。')
            except (OSError, ProtocolError):
                self._mark_attempt_state(job_id, 'lost', check_status='verifying', check_reason='terminal_unreadable')
                continue
            if outcome is not None:
                self._settle_from_files(dict(row), outcome, recovering=True)
                continue
            self._mark_attempt_terminal(
                job_id, state='interrupted', error_code='worker.interrupted',
                error_message='Previous Worker ended before a verified terminal state was recorded.',
            )

    def _retry_inferred_interruption(self, row):
        """Repair only an unsealed attempt with a complete, consistent child result."""
        jid = row['job_id']
        folder = self.job_dir(row['session_id'], jid)
        proof = Settlement(self, row)
        with proof.pins:
            try:
                if not (folder / 'terminal.json').is_file():
                    return
                lock = folder / 'child.lock'
                if lock.exists():
                    _require_local_regular_file(self.root, lock)
                    proof.pins.enter_context(hold_lock(lock))
                _, record = self._seal_submission(row)
                if 'terminal_summary' in record:
                    return
                _pin_members(proof.pins, self.root, self._root_final_path, folder, ('events.jsonl',))
                last, _, _ = _lifecycle(folder / 'events.jsonl', jid)
                if last.get('state') in TERMINAL and last['state'] != 'completed':
                    return
                proof.verify()
                if proof.info is None or proof.state != 'completed':
                    return
                entry = self._db().execute('SELECT * FROM entries WHERE number=?', (row['number'],)).fetchone()
                expected = _indexed_summary(row, entry)
                expected['state'] = 'completed'
                proof.check(record, expected, terminal_digest(proof.terminal))
            except _SEAL_ERRORS:
                return
            self._settle_from_files(dict(row), proof.terminal, proof)

    def _mark_attempt_state(self, job_id: str, state: str, *, check_status: str = 'ok', check_reason: str = '') -> None:
        conn = self._db()
        now = utc_now()
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('UPDATE attempts SET state = ?, updated_utc = ? WHERE job_id = ?', (state, now, job_id))
        conn.execute(
            'UPDATE entries SET state = ?, check_status = ?, check_reason = ?, updated_utc = ?, row_version = row_version + 1 WHERE current_job_id = ?',
            (state, check_status, check_reason, now, job_id),
        )
        self._bump_revision(conn)
        conn.execute('COMMIT')

    def _mark_attempt_terminal(self, job_id: str, *, state: str, error_code: str, error_message: str) -> None:
        conn = self._db()
        now = utc_now()
        row = conn.execute('SELECT * FROM attempts WHERE job_id = ?', (job_id,)).fetchone()
        if row is None:
            return
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(
            'UPDATE attempts SET state = ?, updated_utc = ?, error_code = ?, error_message = ? WHERE job_id = ?',
            (state, now, error_code, error_message, job_id),
        )
        entry = conn.execute('SELECT * FROM entries WHERE number = ?', (row['number'],)).fetchone()
        if entry is not None:
            # Failed/interrupted resume attempt must preserve parent's resumable paused entry state.
            if row['parent_job_id'] and entry['last_paused_job_id']:
                conn.execute(
                    'UPDATE entries SET updated_utc = ?, row_version = row_version + 1 WHERE number = ?',
                    (now, row['number']),
                )
            else:
                conn.execute(
                    'UPDATE entries SET state = ?, updated_utc = ?, row_version = row_version + 1 WHERE number = ?',
                    (state, now, row['number']),
                )
        self._bump_revision(conn)
        conn.execute('COMMIT')

    def _extract_run_summary(self, session_id: str, request_id: str, state: str, converged: bool | None) -> dict[str, Any]:
        out_dir = self.run_output_dir(session_id, request_id)
        info: dict[str, Any] = {
            'case_id': None, 'run_id': None, 'result_id': None, 'result_sha256': None,
            'q_value': None, 'q_unit': None, 'q_status': None,
            'converged': None, 'physical': None, 'applicability': None, 'design': None,
            'checkpoint_meta': None, 'actual_shape': None,
        }
        run_json = out_dir / 'run.json'
        if run_json.is_file() and not _is_reparse_or_symlink(run_json):
            try:
                rd = _read_bounded_json(self.root, run_json)
                if isinstance(rd, dict):
                    # For cancellations, only _verified_stop can supply the case ID for a pending seal.
                    if state != 'cancelled':
                        info['case_id'] = rd.get('case_id')
                    info['run_id'] = rd.get('run_id')
                    if state == 'completed':
                        info['run_sha256'] = _sha256_file(self.root, run_json)
                    if state == 'paused':
                        with ExitStack() as pins:
                            _pin_members(pins, self.root, self._root_final_path, out_dir, _CHECKPOINT_FILES)
                            info['checkpoint_meta'] = _checkpoint_evidence(out_dir)
            except Exception:
                pass
        metrics_json = out_dir / 'metrics.json'
        if state == 'completed' and metrics_json.is_file() and not _is_reparse_or_symlink(metrics_json):
            try:
                from tm1.file_io.metrics_io import load_metrics
                _ensure_local_subtree(self.root, metrics_json)
                info['metrics_sha256'] = _sha256_file(self.root, metrics_json)
                perf = load_metrics(metrics_json)
                info['result_id'] = perf.source_result_id
                info.update(_metric_fields(perf))
                info['nu_only_applicability'] = is_nu_only_applicability(perf.qualification, converged)
            except Exception:
                pass
        results_h5 = out_dir / 'results.h5'
        if state == 'completed' and results_h5.is_file() and not _is_reparse_or_symlink(results_h5):
            try:
                info['result_sha256'] = _sha256_file(self.root, results_h5)
            except Exception:
                pass
        return info

    def prepare_settlement(self, job_id):
        row = self._db().execute('SELECT * FROM attempts WHERE job_id = ?', (job_id,)).fetchone()
        if row is None:
            return None
        return Settlement(self, row)

    def _seal_submission(self, attempt):
        jid = attempt['job_id']
        path = self.job_dir(attempt['session_id'], jid) / 'history.json'
        record = _read_bounded_json(self.root, path)
        conn = self._db()
        entry = conn.execute('SELECT * FROM entries WHERE number=?', (attempt['number'],)).fetchone()
        self._verify_record_binding(conn, entry, attempt, record, jid=jid)
        if (compact(record['build_fingerprint']) != attempt['build_fingerprint_json']
                or record['created_utc'] != attempt['created_utc']):
            raise ProtocolError(-32000, 'history.invalid', '提交的构建或时间已改变。')
        return path, record

    def _publish_seal(self, path, record, summary):
        if compact(_read_bounded_json(self.root, path)) != compact(record):
            raise ProtocolError(-32000, 'history.invalid', '封存期间提交记录已改变。')
        if 'terminal_summary' in record:
            # A previous replacement can precede the SQLite commit.
            saved = record['terminal_summary']
            if compact(saved) == compact(summary):
                return
            _check_existing_seal(saved, summary)
        publish(path, dict(record, terminal_summary=summary))

    def _seal_events(self, record, stamp):
        """A seal cannot precede the submission or the parent state it records."""
        when = _timestamp(stamp)
        if when < _timestamp(record['created_utc']):
            raise ValueError('Seal precedes submission')
        if record.get('terminal_summary', {}).get('state') in ('completed', 'paused'):
            out = self.run_output_dir(record['session_id'], record['request_id'])
            run = _read_bounded_json(self.root, out / 'run.json')
            if when < _timestamp(run['updated_utc']):
                raise ValueError('Seal precedes run completion')
        jid = record['job_id']
        folder = self.job_dir(record['session_id'], jid)
        with ExitStack() as pins:
            _pin_members(pins, self.root, self._root_final_path, folder, ('events.jsonl',))
            return _lifecycle(folder / 'events.jsonl', jid, sealed_at=when)

    def _recover_seal(self, record, summary, terminal_sha, *, provisional):
        """Only an unfinished attempt can adopt a timestamp from a previous worker."""
        saved = record.get('terminal_summary')
        stamp = saved['updated_utc'] if provisional and saved is not None else summary['updated_utc']
        if summary['state'] in ('completed', 'paused'):
            if saved is not None:
                last, _, _ = self._seal_events(record, stamp)
                if last.get('state') in TERMINAL and last['state'] != summary['state']:
                    raise ValueError('Conflicting parent outcome')
            actual = dict(summary, updated_utc=stamp)
        else:
            actual = self._verified_stop(record, stamp, summary['state'], terminal_sha)
            _check_summary(dict(summary, updated_utc=stamp), actual, partial=True)
        if saved is not None:
            _check_existing_seal(saved, actual)
        return actual

    def _queue_missing_seal(self, jid):
        """Verify a legacy entry before adding the missing seal or index digest."""
        conn = self._db()
        attempt = conn.execute("SELECT * FROM attempts WHERE job_id=? AND state IN ('completed', 'cancelled')",
                               (jid,)).fetchone()
        if attempt is None:
            return
        try:
            folder = self.job_dir(attempt['session_id'], jid)
            record = _read_bounded_json(self.root, folder / 'history.json')
            if 'terminal_summary' in record:
                if attempt['state'] == 'cancelled':
                    if all(attempt[k] and record['terminal_summary'].get(k) for k in ('case_id', 'run_id')):
                        return
                elif attempt['metrics_sha256'] is not None:
                    return
            _, record = self._seal_submission(attempt)
            entry = conn.execute('SELECT * FROM entries WHERE number=?', (attempt['number'],)).fetchone()
            if attempt['state'] == 'cancelled':
                verified = self._verified_summary(record, attempt)
                if ('terminal_summary' in record and verified == record['terminal_summary']
                        and all(attempt[k] == verified[k] for k in ('case_id', 'run_id'))):
                    return
                self._publish_seal(folder / 'history.json', record, verified)
                self._finish_seal(jid, verified)
                return
            if 'terminal_summary' in record:
                verified = self._verified_summary(record, attempt)
                _check_verified_index(attempt, entry, verified)
                self._finish_seal(jid, verified)
                return
            summary = _indexed_summary(attempt, entry)
            terminal = _read_bounded_json(self.root, folder / 'terminal.json')
            terminal_sha = terminal_digest(terminal)
        except _SEAL_ERRORS:
            return
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('INSERT INTO pending_seals VALUES (?, ?, ?)', (jid, terminal_sha, compact(summary)))
            conn.execute("""UPDATE entries SET check_status='verifying', check_reason='seal_pending'
                            WHERE current_job_id=?""", (jid,))
            self._bump_revision(conn)

    @staticmethod
    def _index_evidence(conn, jid, summary, *, sealed):
        checkpoint = summary.get('checkpoint_meta')
        conn.execute(
            '''UPDATE attempts SET case_id=?, run_id=?, result_id=?, result_sha256=?, metrics_sha256=?, checkpoint_meta_json=?
               WHERE job_id=?''',
            (summary['case_id'], summary['run_id'], summary['result_id'], summary['result_sha256'],
             summary.get('metrics_sha256'), compact(checkpoint) if checkpoint is not None else None, jid),
        )
        if summary['state'] == 'completed':
            # Do not display unverified metrics while an output or submission is locked.
            values = summary if sealed else {}
            conn.execute(
                '''UPDATE entries SET q_value=?, q_unit=?, q_status=?, converged=?,
                   physical_status=?, applicability_status=?, design_status=? WHERE current_job_id=?''',
                (values.get('q_value'), values.get('q_unit'), values.get('q_status'), summary['converged'],
                 values.get('physical'), values.get('applicability'), values.get('design'), jid),
            )

    def retry_pending_seals(self, job_id=None):
        """Retry on the writer. Keep the original result and metrics digests until publication succeeds."""
        conn = self._db()
        if job_id is not None and not conn.execute('SELECT 1 FROM pending_seals WHERE job_id=?', (job_id,)).fetchone():
            self._queue_missing_seal(job_id)
        pending = conn.execute('SELECT * FROM pending_seals WHERE ? IS NULL OR job_id=?',
                               (job_id, job_id)).fetchall()
        for item in pending:
            jid = item['job_id']
            attempt = conn.execute('SELECT * FROM attempts WHERE job_id=?', (jid,)).fetchone()
            try:
                path, record = self._seal_submission(attempt)
                summary = json.loads(item['summary_json'])
                if summary['state'] != attempt['state']:
                    raise ProtocolError(-32000, 'result.invalid', '待封存记录与索引不一致。')
                provisional = summary['updated_utc'] is None
                if provisional:
                    summary['updated_utc'] = attempt['updated_utc']
                job = self.job_store.find(jid) if self.job_store is not None else None
                with ExitStack() as pins:
                    if summary['state'] in ('completed', 'paused'):
                        proof = Settlement(self, attempt)
                        pins.enter_context(proof.pins)
                        proof.verify()
                        summary = proof.check(record, summary, item['terminal_sha256'])
                        if summary['state'] == 'completed':
                            entry = conn.execute('SELECT * FROM entries WHERE number=?', (attempt['number'],)).fetchone()
                            _check_verified_index(attempt, entry, summary, pending=True)
                        else:
                            _check_summary({k: attempt[k] for k in ('case_id', 'run_id')}, summary, partial=True)
                    if provisional or summary['state'] == 'cancelled':
                        summary = self._recover_seal(record, summary, item['terminal_sha256'], provisional=provisional)
                    if summary['state'] == 'cancelled':
                        self._check_cancel_index(attempt, summary, provisional=provisional)
                    if not provisional or 'terminal_summary' not in record:
                        # Fix the proof and timestamp before publishing a new seal.
                        encoded = compact(summary)
                        if encoded != item['summary_json']:
                            conn.execute('UPDATE pending_seals SET summary_json=? WHERE job_id=?', (encoded, jid))
                    self._publish_seal(path, record, summary)
            except _SEAL_ERRORS:
                # Do not replace the original digests with a new observation.
                continue
            self._finish_seal(jid, summary, provisional_time=attempt['updated_utc'] if provisional else None)
            if job is not None:
                job.mark_ready(summary['result_id'], summary.get('calibration_evidence'))

    def _finish_seal(self, jid, summary, *, provisional_time=None):
        with self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if provisional_time is not None and summary['updated_utc'] != provisional_time:
                conn.execute('UPDATE attempts SET updated_utc=? WHERE job_id=?', (summary['updated_utc'], jid))
                # Preserve any newer visibility change on the entry.
                conn.execute('UPDATE entries SET updated_utc=? WHERE current_job_id=? AND updated_utc=?',
                             (summary['updated_utc'], jid, provisional_time))
            self._index_evidence(conn, jid, summary, sealed=True)
            conn.execute('DELETE FROM pending_seals WHERE job_id=?', (jid,))
            conn.execute("""UPDATE entries SET check_status='ok', check_reason=''
                            WHERE current_job_id=? AND check_reason='seal_pending'""", (jid,))
            self._bump_revision(conn)

    def _settle_from_files(self, attempt_row: dict[str, Any], outcome: dict[str, Any], prepared=None, *,
                           recovering=False) -> str | None:
        job_id = attempt_row['job_id']
        state = str(outcome.get('state') or 'failed')
        now = utc_now()
        terminal_sha = terminal_digest(outcome)
        with ExitStack() as pins:
            if state in ('completed', 'paused'):
                if prepared is None or prepared.row != attempt_row:
                    prepared = Settlement(self, attempt_row)
                    pins.enter_context(prepared.pins)
                    prepared.capture()
                info = prepared.info or prepared.partial
            else:
                info = self._extract_run_summary(attempt_row['session_id'], attempt_row['request_id'], state, None)
            terminal = _terminal_summary(outcome, info, now)
            if recovering and 'warnings' not in outcome:
                terminal['warnings'] = None
            try:
                path, record = self._seal_submission(attempt_row)
                if state in ('completed', 'paused'):
                    terminal = prepared.check(record, terminal, terminal_sha)
                if recovering or state == 'cancelled':
                    terminal = self._recover_seal(record, terminal, terminal_sha, provisional=recovering)
            except _SEAL_ERRORS:
                # No terminal timestamp was committed before this recovery attempt.
                self._stage_seal(attempt_row, terminal_sha, terminal, provisional=recovering)
                return None
            # Commit the same timestamp and evidence before history.json can become visible.
            self._stage_seal(attempt_row, terminal_sha, terminal)
            try:
                self._publish_seal(path, record, terminal)
            except _SEAL_ERRORS:
                return None
            self._finish_seal(job_id, terminal)
            if 'calibration_evidence' in terminal:
                outcome['calibration_evidence'] = terminal['calibration_evidence']
            return terminal['result_id']

    def _stage_seal(self, attempt_row, terminal_sha, terminal, *, provisional=False):
        job_id, state, now = attempt_row['job_id'], terminal['state'], terminal['updated_utc']
        conn = self._db()
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(
            '''UPDATE attempts SET state = ?, updated_utc = ?, error_code = ?, error_message = ?
               WHERE job_id = ?''',
            (state, now, terminal['error_code'], terminal['error_message'], job_id),
        )
        # Only the pending proof can have an unknown time. Both index columns require a timestamp.
        pending = dict(terminal, updated_utc=None) if provisional else terminal
        conn.execute('INSERT INTO pending_seals VALUES (?, ?, ?)', (job_id, terminal_sha, compact(pending)))
        check, reason = 'verifying', 'seal_pending'
        entry = conn.execute('SELECT * FROM entries WHERE number = ?', (attempt_row['number'],)).fetchone()
        if entry is not None:
            if state == 'completed':
                conn.execute(
                    '''UPDATE entries SET current_job_id = ?, last_paused_job_id = NULL, state = ?,
                       updated_utc = ?, check_status = ?, check_reason = ?, build_fingerprint_json = ?,
                       row_version = row_version + 1 WHERE number = ?''',
                    (
                        job_id, state, now,
                        check, reason, attempt_row['build_fingerprint_json'], attempt_row['number'],
                    ),
                )
            elif state == 'paused':
                conn.execute(
                    '''UPDATE entries SET current_job_id = ?, last_paused_job_id = ?, state = ?,
                       updated_utc = ?, check_status = ?, check_reason = ?,
                       build_fingerprint_json = ?, row_version = row_version + 1 WHERE number = ?''',
                    (job_id, job_id, state, now, check, reason, attempt_row['build_fingerprint_json'], attempt_row['number']),
                )
            elif attempt_row['parent_job_id'] and entry['last_paused_job_id']:
                # Failed/cancelled/interrupted resume attempt leaves parent paused checkpoint intact.
                conn.execute(
                    'UPDATE entries SET updated_utc = ?, row_version = row_version + 1 WHERE number = ?',
                    (now, attempt_row['number']),
                )
            else:
                conn.execute(
                    '''UPDATE entries SET state = ?, updated_utc = ?, check_status = ?, check_reason = ?,
                       row_version = row_version + 1 WHERE number = ?''',
                    (state, now, check, reason, attempt_row['number']),
                )
        self._index_evidence(conn, job_id, terminal, sealed=False)
        self._bump_revision(conn)
        conn.execute('COMMIT')

    def on_job_settled(self, job: Any, prepared=None) -> None:
        pins = self._resume_pins.pop(job.job_id, None)
        if pins is not None:
            pins.close()
        conn = self._db()
        row = conn.execute('SELECT * FROM attempts WHERE job_id = ?', (job.job_id,)).fetchone()
        if row is None:
            return
        if row['state'] in TERMINAL:
            self.retry_pending_seals(job.job_id)
            return
        if job.state == 'lost':
            self._mark_attempt_state(job.job_id, 'lost', check_status='verifying', check_reason='terminal_unreadable')
            return
        snap = job.snapshot()
        snap['warnings'] = [
            {'message': str(event['data']['message'])[:1024]} for event in job.log
            if event['type'] == 'warning' and event['data'].get('message')
        ][:256]
        result_id = self._settle_from_files(dict(row), snap, prepared)
        if job.state == 'completed' and not result_id:
            job.archive_required = True
        else:
            job.mark_ready(result_id, snap.get('calibration_evidence'))

    def _listed_evidence(self, row, attempt, policy):
        """Verify display fields against a parent binding or the original result."""
        jid = row['current_job_id']
        if row['check_status'] == 'verifying':
            return None, False
        if row['state'] == 'completed':
            # Keep this status if the submission is missing or locked.
            policy.update(check_status='verifying', check_reason='seal_pending')
        if not attempt or attempt['job_id'] != jid:
            return None, False
        inlets = None
        try:
            sid = _require_session_id(attempt['session_id'])
            folder = self.runs_dir / sid / 'jobs' / _require_uuid(jid, 'job_id')
            with ExitStack() as pins:
                _pin_members(pins, self.root, self._root_final_path, folder, ('history.json',))
                rec = _read_bounded_json(self.root, folder / 'history.json')
                cfg, res, _, _ = self._verify_record_binding(self._db(), row, attempt, rec, jid=jid)
                if self.hx:
                    policy.update(physics_label=physics_label(cfg), read_only=not cfg['flags'].get('desktop_hx_v1', False))
                if row['state'] == 'completed':
                    from tm1.file_io.metrics_io import load_metrics
                    terminal = rec.get('terminal_summary')
                    if not attempt['metrics_sha256'] or not attempt['result_sha256'] or not isinstance(terminal, dict):
                        return inlet_summary(cfg, res), False
                    indexed = _indexed_summary(attempt, row)
                    _check_summary(indexed, terminal)
                    # A completed parent event supplies an independent binding without reading HDF5.
                    _pin_members(pins, self.root, self._root_final_path, folder, ('events.jsonl',))
                    last, _, _ = _lifecycle(folder / 'events.jsonl', jid)
                    binding = {}
                    if last.get('state') in TERMINAL:
                        if last['state'] != 'completed':
                            return inlet_summary(cfg, res), False
                        binding = last.get('summary', {})
                    out = self.run_output_dir(sid, attempt['request_id'])
                    _pin_members(pins, self.root, self._root_final_path, out, ('metrics.json',))
                    path = out / 'metrics.json'
                    if path.stat().st_size > MAX_META_FILE_BYTES or _sha256_file(self.root, path) != attempt['metrics_sha256']:
                        return inlet_summary(cfg, res), False
                    if any(k in binding for k in _OUTPUT_DIGESTS):
                        # A partial parent binding cannot substitute for a complete one.
                        if not _HEX64_RE.fullmatch(binding['run_sha256']):
                            return inlet_summary(cfg, res), False
                        _check_summary({k: binding[k] for k in ('metrics_sha256', 'result_sha256')}, indexed)
                        perf = load_metrics(path)
                        _check_summary(dict(_metric_fields(perf), result_id=perf.source_result_id), indexed)
                    else:
                        # Legacy children and recovered jobs can lack a terminal parent event.
                        _pin_members(pins, self.root, self._root_final_path, out, ('results.h5',))
                        result = out / 'results.h5'
                        if _sha256_file(self.root, result) != attempt['result_sha256']:
                            return inlet_summary(cfg, res), False
                        _, perf = verified_archive_metrics(result, path, attempt, row)
                if self.hx and not policy['read_only'] and attempt['state'] == 'completed':
                    from tm1.preprocess.desktop_hx import _verify_seal
                    evidence = rec['terminal_summary']['calibration_evidence']
                    _verify_seal(evidence)
                    if evidence['stage'] != 'solved' or evidence['resources_sha256'] != rec['physics']['resources_sha256']:
                        raise ValueError('invalid evidence')
                    policy['calibration_summary'] = evidence['overall']
                inlets = inlet_summary(cfg, res)
                policy.update(check_status=row['check_status'], check_reason=row['check_reason'])
                if cfg['flags'].get('desktop_hx_v1') or row['state'] != 'completed':
                    return inlets, False
                return inlets, (terminal.get('nu_only_applicability', True) is True
                                and is_nu_only_applicability(perf.qualification, terminal['converged']))
        except (ProtocolError, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            return inlets, False

    def _entry_summary(self, row: sqlite3.Row, *, qualification=None, attempt=None, inlets=None) -> dict[str, Any]:
        policy = {}
        if qualification is None:
            if attempt is None:
                attempt = self._db().execute('SELECT * FROM attempts WHERE job_id=?', (row['current_job_id'],)).fetchone()
            inlets, nu = self._listed_evidence(row, attempt, policy)
            if self.hx and inlets is None:
                policy.update(physics_label='口径未核实', read_only=True)
        else:
            nu = is_nu_only_applicability(qualification, row['converged'] == 1)
        shape = json.loads(row['actual_shape_json']) if row['actual_shape_json'] else None
        saved_fp = json.loads(row['build_fingerprint_json'])
        mismatches = compare_build_fingerprints(saved_fp, self.build_fingerprint)
        status = policy.get('check_status', row['check_status'])
        verified = status != 'verifying'
        return {
            **policy,
            'number': int(row['number']),
            'root_job_id': row['root_job_id'],
            'job_id': row['current_job_id'],
            'last_paused_job_id': row['last_paused_job_id'],
            'attempt_no': int(row['latest_attempt_no']),
            'created_utc': row['created_utc'],
            'updated_utc': row['updated_utc'],
            'label': row['label'],
            'source_kind': row['source_kind'],
            'source_ref': row['source_ref'],
            'dimension': int(row['dimension']),
            'topology': row['topology'],
            'fluid_A': row['fluid_a'],
            'fluid_B': row['fluid_b'],
            'actual_shape': shape,
            'Q': {k: row['q_' + k] if verified else None for k in ('value', 'unit', 'status')},
            'converged': None if not verified or row['converged'] is None else bool(row['converged']),
            'nu_only_applicability': verified and nu,
            'inlet_summary': inlets,
            'eligibility': {
                k: row[k + '_status'] if verified else None for k in ('physical', 'applicability', 'design')
            },
            'state': row['state'],
            'hidden': bool(row['hidden']),
            'row_version': int(row['row_version']),
            'check_status': status,
            'check_reason': policy.get('check_reason', row['check_reason']),
            'same_build': not mismatches,
            'build_mismatches': mismatches,
        }

    def submit(
        self,
        service: Any,
        *,
        request_id: str,
        kind: str,
        config: Any = None,
        resolved: Any = None,
        source: Any = None,
        grid_summary: Any = None,
        preflight_warnings: Any = None,
        physics: Any = None,
        parent_job_id: str | None = None,
        parent_row_version: int | None = None,
        cpu_limit: int | None = None,
        compute_meta: dict | None = None,
    ) -> dict[str, Any]:
        req_id = _require_uuid(request_id, 'params.request_id')
        if kind not in ('full', 'resume'):
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.kind: expected full or resume', path='params.kind')
        idempotency_key = f'run-{req_id}'

        conn = self._db()
        if kind == 'full':
            existing = conn.execute('SELECT * FROM attempts WHERE request_id = ? OR idempotency_key = ?',
                                    (req_id, idempotency_key)).fetchone()
            decode = require_executable if self.hx else decode_desktop_config
            cfg_obj, dim, _ = decode(config)
            res_obj, res_dim, _ = decode(resolved if resolved is not None else config)
            if res_dim != dim:
                raise ProtocolError(-32000, 'input.invalid', 'Resolved config dimension disagrees with original config.', field='resolved')
            canon_cfg = cfg_obj.to_dict()
            canon_res = res_obj.to_dict()
            clean_source, source_ref = _sanitize_source(source)
            if self.hx:
                from tm1.preprocess.api import resolve_inlet_flow_config
                from .query import preflight, preview_grid
                from tm1.preprocess.desktop_hx import accepted_resources_sha256
                if resolved is None or resolve_inlet_flow_config(cfg_obj).to_dict() != canon_res:
                    raise ProtocolError(-32000, 'input.invalid', '入口解析与预检不一致。', field='resolved')
                grid = preview_grid(canon_cfg, hx=True)
                flight = preflight(canon_res, hx=True)
                if (grid['errors'] or flight['errors'] or not flight['calibration_evidence']
                        or not isinstance(grid_summary, dict) or grid_summary.get('actual_shape') != grid['actual_shape']):
                    raise ProtocolError(-32000, 'input.invalid', '请重新核对网格及预检。', field='grid_summary')
                evidence = flight['calibration_evidence']
                if (not isinstance(physics, dict) or type(physics.get('revision')) is not int or physics['revision'] < 0):
                    raise ProtocolError(-32000, 'input.invalid', '预检版本无效。', field='physics')
                # Only a retry can use an earlier preflight. The request digest below binds its exact bytes.
                if existing is not None and physics.get('resources_sha256') != evidence['resources_sha256']:
                    valid = physics.get('resources_sha256') in accepted_resources_sha256()
                else:
                    valid = physics == dict(revision=physics['revision'], resources_sha256=evidence['resources_sha256'],
                                            evidence_sha256=evidence['overall']['evidence_sha256'])
                if not valid:
                    raise ProtocolError(-32000, 'input.invalid', '预检版本或实验标定证据已变更。', field='physics')
                if clean_source['kind'] == 'history':
                    if 'job_id' not in clean_source:
                        raise ProtocolError(-32000, 'history.invalid', '请从历史重新复制带来源摘要的草稿。')
                    origin = conn.execute('SELECT * FROM attempts WHERE job_id=?', (clean_source['job_id'],)).fetchone()
                    if not origin or origin['number'] != clean_source['number']:
                        raise ProtocolError(-32000, 'history.invalid', '历史来源不一致。')
                    entry = conn.execute('SELECT row_version FROM entries WHERE number=?', (origin['number'],)).fetchone()
                    saved = self.parameters(job_id=origin['job_id'], row_version=entry['row_version'])
                    if _digest(saved['config']) != clean_source['config_sha256']:
                        raise ProtocolError(-32000, 'history.invalid', '历史来源摘要不一致。')
            elif physics is not None:
                raise ProtocolError(-32000, 'input.invalid', '此 Worker 未启用桌面实验标定。', field='physics')
            if clean_source['kind'] == 'study':
                clean_source['label'] = '研究构型' if _digest(canon_cfg) == clean_source['config_sha256'] else '基于研究修改'
            warnings_list = []
            if preflight_warnings is not None:
                if not isinstance(preflight_warnings, list) or len(preflight_warnings) > 256:
                    raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.preflight_warnings: invalid list', path='params.preflight_warnings')
                for item in preflight_warnings:
                    if isinstance(item, dict) and isinstance(item.get('message'), str):
                        warnings_list.append({'message': item['message'][:1024]})
            g_summary = grid_summary if isinstance(grid_summary, dict) else None
            actual_shape = None
            if g_summary and isinstance(g_summary.get('actual_shape'), list):
                actual_shape = [int(x) for x in g_summary['actual_shape']]
            else:
                s = canon_res['solver']
                actual_shape = [s['Nx'], s['Ny'], s['Nz']] if dim == 3 else [s['Nx'], s['Ny']]

            if existing is not None:
                frozen = self._retry_resources(conn, existing, 'run.full')
                if cpu_limit is not None or compute_meta is not None:
                    if not valid_meta(compute_meta):
                        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid compute metadata.')
                    if compute_meta['mode'] == 'auto':
                        if cpu_limit is not None:
                            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Auto compute mode cannot override cpu_limit.')
                        if frozen['compute_meta'] != compute_meta:
                            raise ProtocolError(-32000, 'job.idempotency_conflict', 'The submit resources differ.')
                    elif (type(cpu_limit) is not int or cpu_limit != frozen['cpu_limit']
                            or compute_meta != frozen['compute_meta']):
                        raise ProtocolError(-32000, 'job.idempotency_conflict', 'The submit resources differ.')
                if existing['request_digest'] != _full_request_digest(canon_cfg, canon_res, clean_source, physics=physics, **frozen):
                    raise ProtocolError(-32000, 'job.idempotency_conflict', 'The submit request_id has different arguments.')
                return self._existing_submit_reply(service, existing)

            if getattr(service, 'studies', None) is not None:
                service.ensure_idle()
                if clean_source['kind'] == 'study':
                    service.studies.check_origin(clean_source)
            cpu_limit, compute_meta = freeze_compute(service, canon_res, cpu_limit, compute_meta)
            interval = DESKTOP_CHECKPOINT_INTERVAL_S
            frozen = dict(cpu_limit=cpu_limit, checkpoint_interval_s=interval, compute_meta=compute_meta)
            req_digest = _full_request_digest(canon_cfg, canon_res, clean_source, physics=physics, **frozen)

            # Reserve job UUID and entry number before creating job files or spawning.
            job_id = str(uuid4())
            while conn.execute('SELECT 1 FROM attempts WHERE job_id = ?', (job_id,)).fetchone() is not None:
                job_id = str(uuid4())
            now = utc_now()
            fp_json = compact(self.build_fingerprint)
            conn.execute('BEGIN IMMEDIATE')
            cur = conn.execute(
                '''INSERT INTO entries (
                    root_job_id, current_job_id, last_paused_job_id, latest_attempt_no,
                    created_utc, updated_utc, label, source_kind, source_ref,
                    dimension, topology, fluid_a, fluid_b, actual_shape_json,
                    state, hidden, row_version, build_fingerprint_json
                ) VALUES (?, ?, NULL, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, 1, ?)''',
                (
                    job_id, job_id, now, now, clean_source['label'], clean_source['kind'], source_ref,
                    dim, canon_cfg['geometry']['tpms'], canon_cfg['fluid_A']['type'], canon_cfg['fluid_B']['type'],
                    compact(actual_shape), fp_json,
                ),
            )
            number = int(cur.lastrowid)
            conn.execute(
                '''INSERT INTO attempts (
                    job_id, root_job_id, parent_job_id, number, attempt_no,
                    request_id, idempotency_key, request_digest, session_id,
                    route, cpu_limit, checkpoint_interval_s, state, created_utc, updated_utc,
                    build_fingerprint_json
                ) VALUES (?, ?, NULL, ?, 1, ?, ?, ?, ?, 'run.full', ?, ?, 'pending', ?, ?, ?)''',
                (
                    job_id, job_id, number, req_id, idempotency_key, req_digest,
                    self.session_id, cpu_limit, interval,
                    now, now, fp_json,
                ),
            )
            self._bump_revision(conn)
            conn.execute('COMMIT')

            out_dir = self.run_output_dir(self.session_id, req_id)
            run_args = {
                **({'physics': physics} if self.hx else {}),
                'config': canon_res,
                'output_dir': str(out_dir),
                'checkpoint_interval_s': interval,
            }
            job, created = service.store.accept(idempotency_key, 'run.full', run_args, cpu_limit, job_id=job_id,
                                                compute_meta=compute_meta, attempt_no=1)
            publish(job.directory / 'history.json', {
                'format': RECORD_FORMAT, **frozen,
                'number': number,
                'root_job_id': job_id,
                'job_id': job_id,
                'parent_job_id': None,
                'attempt_no': 1,
                'request_id': req_id,
                'idempotency_key': idempotency_key,
                'request_digest': req_digest,
                'session_id': self.session_id,
                'route': 'run.full',
                'created_utc': now,
                'source': clean_source,
                'label': clean_source['label'],
                **({'physics': physics} if self.hx else {}),
                'config': canon_cfg,
                'resolved': canon_res,
                'inlets_k': [canon_res['fluid_A']['T_in_K'], canon_res['fluid_B']['T_in_K']],
                'grid_summary': g_summary,
                'preflight_warnings': warnings_list,
                'build_fingerprint': self.build_fingerprint,
            })
            self._mark_attempt_state(job_id, 'submitted')
            if created:
                service.spawn(job)
            return {
                'job': job.snapshot(),
                'number': number,
                'root_job_id': job_id,
                'attempt_no': 1,
                'created': created,
            }

        # kind == 'resume'
        p_jid = _require_uuid(parent_job_id, 'params.parent_job_id')
        p_ver = _require_pos_int(parent_row_version, 'params.parent_row_version')
        if cpu_limit is not None or compute_meta is not None:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'A resume inherits its original compute resources.')
        existing = conn.execute('SELECT * FROM attempts WHERE request_id = ? OR idempotency_key = ?', (req_id, idempotency_key)).fetchone()
        if existing is not None:
            frozen = self._retry_resources(conn, existing, 'run.resume')
            if existing['request_digest'] != _resume_digest(p_jid, **frozen):
                raise ProtocolError(-32000, 'job.idempotency_conflict', 'The resume request_id has different arguments.')
            return self._existing_submit_reply(service, existing)

        if getattr(service, 'studies', None) is not None:
            service.ensure_idle()
        with ExitStack() as pins:
            check = self._check_resume(p_jid, p_ver, pins)
            if not check['allowed']:
                raise ProtocolError(-32000, 'history.resume_rejected', check['reason'], mismatches=check['mismatches'])

            parent = conn.execute('SELECT * FROM attempts WHERE job_id = ?', (p_jid,)).fetchone()
            entry = conn.execute('SELECT * FROM entries WHERE number = ?', (parent['number'],)).fetchone()
            parent_rec = _read_bounded_json(self.root, self.job_dir(parent['session_id'], p_jid) / 'history.json')
            self._verify_record_binding(conn, entry, parent, parent_rec, jid=p_jid)
            frozen = _inherited(parent_rec)
            cpu_limit, interval = frozen['cpu_limit'], frozen['checkpoint_interval_s']
            compute_meta = frozen['compute_meta']
            req_digest = _resume_digest(p_jid, **frozen)
            parent_ckpt = self.run_output_dir(parent['session_id'], parent['request_id']) / 'checkpoint.h5'
            _ensure_local_subtree(self.root, parent_ckpt)

            out_dir = self.run_output_dir(self.session_id, req_id)
            if out_dir.exists():
                raise ProtocolError(-32000, 'history.conflict', 'The output directory already exists.')
            job_id = str(uuid4())
            while conn.execute('SELECT 1 FROM attempts WHERE job_id = ?', (job_id,)).fetchone() is not None:
                job_id = str(uuid4())
            now = utc_now()
            fp_json = compact(self.build_fingerprint)
            next_attempt = int(entry['latest_attempt_no']) + 1
            number = int(entry['number'])
            root_job_id = entry['root_job_id']

            conn.execute('BEGIN IMMEDIATE')
            upd = conn.execute(
                'UPDATE entries SET latest_attempt_no = ?, updated_utc = ?, row_version = row_version + 1 WHERE number = ? AND row_version = ?',
                (next_attempt, now, number, p_ver),
            )
            if upd.rowcount == 0:
                conn.execute('ROLLBACK')
                raise ProtocolError(-32000, 'history.conflict', 'History entry changed before resume could start.')
            conn.execute(
                '''INSERT INTO attempts (
                    job_id, root_job_id, parent_job_id, number, attempt_no,
                    request_id, idempotency_key, request_digest, session_id,
                    route, cpu_limit, checkpoint_interval_s, state, created_utc, updated_utc,
                    build_fingerprint_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'run.resume', ?, ?, 'pending', ?, ?, ?)''',
                (
                    job_id, root_job_id, p_jid, number, next_attempt,
                    req_id, idempotency_key, req_digest, self.session_id,
                    cpu_limit, interval, now, now, fp_json,
                ),
            )
            self._bump_revision(conn)
            conn.execute('COMMIT')

            run_args = {
                'checkpoint_file': str(parent_ckpt),
                'output_dir': str(out_dir),
                'checkpoint_interval_s': interval,
            }
            job, created = service.store.accept(idempotency_key, 'run.resume', run_args, cpu_limit, job_id=job_id,
                                                compute_meta=compute_meta, attempt_no=next_attempt)
            publish(job.directory / 'history.json', {
                'format': RECORD_FORMAT, **frozen,
                'number': number,
                'root_job_id': root_job_id,
                'job_id': job_id,
                'parent_job_id': p_jid,
                'attempt_no': next_attempt,
                'request_id': req_id,
                'idempotency_key': idempotency_key,
                'request_digest': req_digest,
                'session_id': self.session_id,
                'route': 'run.resume',
                'created_utc': now,
                'source': parent_rec['source'],
                'label': parent_rec['label'],
                **({'physics': parent_rec['physics']} if self.hx else {}),
                'config': parent_rec['config'],
                'resolved': parent_rec['resolved'],
                'inlets_k': parent_rec['inlets_k'],
                'grid_summary': parent_rec.get('grid_summary'),
                'preflight_warnings': parent_rec.get('preflight_warnings', []),
                'build_fingerprint': self.build_fingerprint,
            })
            self._mark_attempt_state(job_id, 'submitted')
            if created:
                self._resume_pins[job_id] = pins.pop_all()
                service.spawn(job)
            return {
                'job': job.snapshot(),
                'number': number,
                'root_job_id': root_job_id,
                'attempt_no': next_attempt,
                'created': created,
            }

    def _retry_resources(self, conn, attempt, route):
        if attempt['route'] != route:
            raise ProtocolError(-32000, 'job.idempotency_conflict', 'The submission route differs.')
        jid = attempt['job_id']
        rec = _read_bounded_json(self.root, self.job_dir(attempt['session_id'], jid) / 'history.json')
        entry = conn.execute('SELECT * FROM entries WHERE number = ?', (attempt['number'],)).fetchone()
        self._verify_record_binding(conn, entry, attempt, rec, jid=jid)
        return _resources(rec)

    def _existing_submit_reply(self, service: Any, row: sqlite3.Row) -> dict[str, Any]:
        job_id = row['job_id']
        self.retry_pending_seals(job_id)
        if job := service.store.find(job_id):
            snap = job.snapshot()
        else:
            snap = {
                'job_id': job_id,
                'route': row['route'],
                'state': row['state'],
                'created_utc': row['created_utc'],
                'outputs': {},
                'summary': {},
                'error': {'code': row['error_code'], 'message': row['error_message']} if row['error_code'] else None,
            }
        return {
            'job': snap,
            'number': int(row['number']),
            'root_job_id': row['root_job_id'],
            'attempt_no': int(row['attempt_no']),
            'created': False,
        }

    def lookup(self, request_id: str) -> dict[str, Any]:
        req_id = _require_uuid(request_id, 'params.request_id')
        conn = self._db()
        row = conn.execute('SELECT * FROM attempts WHERE request_id = ?', (req_id,)).fetchone()
        if row is None:
            return {'found': False}
        entry = conn.execute('SELECT * FROM entries WHERE number = ?', (row['number'],)).fetchone()
        source = None
        if entry is not None:
            rec = _read_bounded_json(self.root, self.job_dir(row['session_id'], row['job_id']) / 'history.json')
            self._verify_record_binding(conn, entry, row, rec, jid=row['job_id'])
            source = rec['source']
        reply = {
            'found': True,
            'number': int(row['number']),
            'root_job_id': row['root_job_id'],
            'job_id': row['job_id'],
            'attempt_no': int(row['attempt_no']),
            'state': row['state'],
            'attempt_route': row['route'],
            'row_version': int(entry['row_version']) if entry else 1,
            'hidden': bool(entry['hidden']) if entry else False,
        }
        if source is not None:
            reply['source'] = source
        return reply

    def list_entries(self, *, visibility: str, limit: int = DEFAULT_PAGE_LIMIT, cursor: str | None = None) -> dict[str, Any]:
        if visibility not in ('visible', 'hidden'):
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.visibility: expected visible or hidden', path='params.visibility')
        page_limit = _require_pos_int(limit, 'params.limit', max_value=MAX_PAGE_LIMIT)
        hidden_flag = 1 if visibility == 'hidden' else 0
        before_number: int | None = None
        if cursor is not None:
            if type(cursor) is not str:
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.cursor: expected string', path='params.cursor')
            prefix, _, digits = cursor.partition(':')
            before_number = int(digits) if re.fullmatch(r'[0-9]{1,19}', digits) else None
            if prefix != visibility or before_number is None or before_number > 2**63 - 1:
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.cursor: invalid cursor', path='params.cursor')

        conn = self._db()
        self.retry_pending_seals()
        total = int(conn.execute('SELECT COUNT(*) FROM entries WHERE hidden = ?', (hidden_flag,)).fetchone()[0])
        rev = self._index_revision(conn)
        if before_number is None:
            rows = conn.execute(
                'SELECT * FROM entries WHERE hidden = ? ORDER BY number DESC LIMIT ?',
                (hidden_flag, page_limit + 1),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM entries WHERE hidden = ? AND number < ? ORDER BY number DESC LIMIT ?',
                (hidden_flag, before_number, page_limit + 1),
            ).fetchall()
        has_more = len(rows) > page_limit
        page_rows = rows[:page_limit]
        next_cursor = f'{visibility}:{int(page_rows[-1]["number"])}' if has_more and page_rows else None
        return {
            'items': self._summaries(page_rows),
            'next_cursor': next_cursor,
            'total': total,
            'index_revision': rev,
        }

    def _summaries(self, rows):
        ids = [r['current_job_id'] for r in rows]
        placeholders = ','.join('?' for _ in ids)
        attempts = {a['job_id']: a for a in self._db().execute(
            f'SELECT * FROM attempts WHERE job_id IN ({placeholders})', ids)} if ids else {}
        return [self._entry_summary(r, attempt=attempts.get(r['current_job_id'], {})) for r in rows]

    def batch(self, job_ids):
        """Match only current attempts, including hidden entries."""
        if not isinstance(job_ids, list) or len(job_ids) > 64:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', '一次最多查询 64 项。', path='params.job_ids')
        ids = list(dict.fromkeys(_require_uuid(jid, 'params.job_ids') for jid in job_ids))
        if not ids:
            return {}
        placeholders = ','.join('?' for _ in ids)
        rows = self._db().execute(
            f'SELECT * FROM entries WHERE current_job_id IN ({placeholders})', ids).fetchall()
        return {entry['job_id']: entry for entry in self._summaries(rows)}

    def set_hidden(self, *, job_id: str, hidden: bool, row_version: int) -> dict[str, Any]:
        jid = _require_uuid(job_id, 'params.job_id')
        if type(hidden) is not bool:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.hidden: expected boolean', path='params.hidden')
        ver = _require_pos_int(row_version, 'params.row_version')
        conn = self._db()
        entry = conn.execute('SELECT * FROM entries WHERE current_job_id = ? OR root_job_id = ?', (jid, jid)).fetchone()
        if entry is None:
            raise ProtocolError(-32000, 'history.not_found', 'History entry not found.', job_id=jid)
        if bool(entry['hidden']) == hidden and int(entry['row_version']) in (ver, ver + 1):
            return {
                'item': self._entry_summary(entry),
                'row_version': int(entry['row_version']),
                'index_revision': self._index_revision(conn),
            }
        if int(entry['row_version']) != ver:
            raise ProtocolError(-32000, 'history.conflict', 'History entry version mismatch.', job_id=jid)

        root_id = entry['root_job_id']
        next_ver = ver + 1
        now = utc_now()
        root_attempt = conn.execute('SELECT session_id FROM attempts WHERE job_id = ?', (root_id,)).fetchone()
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(
            'INSERT OR REPLACE INTO hidden_intents (root_job_id, target_hidden, target_row_version, created_utc) VALUES (?, ?, ?, ?)',
            (root_id, int(hidden), next_ver, now),
        )
        conn.execute('COMMIT')

        try:
            if root_attempt is not None:
                vis_path = self.job_dir(root_attempt['session_id'], root_id) / 'visibility.json'
                if vis_path.parent.is_dir():
                    publish(vis_path, {
                        'format': VISIBILITY_FORMAT,
                        'root_job_id': root_id,
                        'hidden': hidden,
                        'row_version': next_ver,
                    })
        except (ProtocolError, OSError) as exc:
            # A failed atomic publication must not replay after the user sees an error.
            conn.execute('DELETE FROM hidden_intents WHERE root_job_id = ?', (root_id,))
            raise ProtocolError(-32000, 'history.visibility_io', 'Cannot save visibility.json.', job_id=jid) from exc

        conn.execute('BEGIN IMMEDIATE')
        conn.execute(
            'UPDATE entries SET hidden = ?, row_version = ?, updated_utc = ? WHERE root_job_id = ?',
            (int(hidden), next_ver, now, root_id),
        )
        conn.execute('DELETE FROM hidden_intents WHERE root_job_id = ?', (root_id,))
        rev = self._bump_revision(conn)
        conn.execute('COMMIT')
        self.revoke_authorization(entry['current_job_id'])
        updated = conn.execute('SELECT * FROM entries WHERE root_job_id = ?', (root_id,)).fetchone()
        return {
            'item': self._entry_summary(updated),
            'row_version': next_ver,
            'index_revision': rev,
        }

    def _verify_chain(self, conn, attempt, rec, config, resolved, source):
        """Check the submission and each parent against the accepted executable job."""
        root_id = attempt['root_job_id']
        number = attempt['number']
        inherited = _inherited(rec)
        physics = rec.get('physics')
        while True:
            jid = attempt['job_id']
            folder = self.job_dir(attempt['session_id'], jid)
            with ExitStack() as pins:
                _pin_members(pins, self.root, self._root_final_path, folder, ('history.json', 'job.json'))
                disk = _read_bounded_json(self.root, folder / 'history.json')
                job = _read_bounded_json(self.root, folder / 'job.json')
            if rec is not None and compact(rec) != compact(disk):
                raise ProtocolError(-32000, 'history.invalid', 'Submission evidence changed.', job_id=jid)
            rec = disk
            frozen = _resources(rec)
            keys = ('job_id', 'parent_job_id', 'root_job_id', 'number', 'attempt_no', 'request_id',
                    'idempotency_key', 'request_digest', 'session_id', 'route')
            if (any(k not in rec or type(rec[k]) is not type(attempt[k]) or rec[k] != attempt[k] for k in keys)
                    or attempt['number'] != number or attempt['root_job_id'] != root_id
                    or any(frozen[k] != attempt[k] for k in ('cpu_limit', 'checkpoint_interval_s'))
                    or rec.get('physics') != physics or (physics is not None) != bool(config['flags'].get('desktop_hx_v1'))
                    or _inherited(rec) != inherited or rec['idempotency_key'] != 'run-' + rec['request_id']
                    or rec.get('config') != config or rec.get('resolved') != resolved or rec.get('source') != source):
                raise ProtocolError(-32000, 'history.invalid', 'Saved submission disagrees with its chain.', job_id=jid)

            args = dict(output_dir=str(self.run_output_dir(rec['session_id'], rec['request_id'])),
                        checkpoint_interval_s=frozen['checkpoint_interval_s'])
            parent = None
            if rec['route'] == 'run.full' and jid == root_id and rec['attempt_no'] == 1 and rec['parent_job_id'] is None:
                digest = _full_request_digest(config, resolved, source, physics=physics, **frozen)
                if physics is not None:
                    args['physics'] = physics
                args['config'] = resolved
            elif rec['route'] == 'run.resume' and jid != root_id:
                parent = conn.execute('SELECT * FROM attempts WHERE job_id = ?', (rec['parent_job_id'],)).fetchone()
                if parent is None or parent['attempt_no'] >= rec['attempt_no']:
                    raise ProtocolError(-32000, 'history.invalid', 'Invalid resume parent.', job_id=jid)
                digest = _resume_digest(parent['job_id'], **frozen)
                args['checkpoint_file'] = str(self.run_output_dir(parent['session_id'], parent['request_id']) / 'checkpoint.h5')
            else:
                raise ProtocolError(-32000, 'history.invalid', 'Invalid history route or root.', job_id=jid)

            if (digest != rec['request_digest'] or not isinstance(job, dict)
                    or job.get('format') != 'tm1_job_v1'
                    or any(job.get(k) != rec[k] for k in ('route', 'job_id', 'idempotency_key'))
                    or type(job.get('cpu_limit')) is not int or job['cpu_limit'] != frozen['cpu_limit']
                    or compact(job.get('args')) != compact(args)
                    or (rec['format'] == RECORD_FORMAT and (
                        compact(job.get('compute_meta')) != compact(frozen['compute_meta'])
                        or type(job.get('attempt_no')) is not int or job['attempt_no'] != rec['attempt_no']))
                    or (rec['format'] == LEGACY_FORMAT and ('compute_meta' in job or 'attempt_no' in job))):
                raise ProtocolError(-32000, 'history.invalid', 'Invalid job or request digest.', job_id=jid)
            if parent is None:
                return
            attempt, rec = parent, None

    def _verify_record_binding(
        self,
        conn: sqlite3.Connection,
        entry: sqlite3.Row,
        attempt: sqlite3.Row,
        rec: Any,
        *,
        jid: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[float]]:
        """Validate history.json structure and cryptographic binding to authoritative SQLite attempt evidence."""
        if (not isinstance(rec, dict)
                or rec.get('format') not in (RECORD_FORMAT, LEGACY_FORMAT)
                or rec.get('job_id') != jid
                or rec.get('root_job_id') != entry['root_job_id']
                or rec.get('session_id') != attempt['session_id']
                or rec.get('request_id') != attempt['request_id']
                or rec.get('route') != attempt['route']
                or rec.get('attempt_no') != int(attempt['attempt_no'])
                or rec.get('number') != int(entry['number'])
                or rec.get('request_digest') != attempt['request_digest']
                or not isinstance(rec.get('config'), dict)
                or not isinstance(rec.get('resolved'), dict)
                or not isinstance(rec.get('source'), dict)
                or not isinstance(rec.get('inlets_k'), list)
                or len(rec['inlets_k']) != 2
                or any(
                    isinstance(v, bool)
                    or not isinstance(v, (int, float))
                    or not math.isfinite(float(v))
                    or float(v) <= 0.0
                    for v in rec['inlets_k']
                )):
            raise ProtocolError(-32000, 'history.invalid', 'Saved history record is invalid or mismatched.', job_id=jid)

        try:
            clean_source, source_ref = _sanitize_source(rec['source'])
            cfg_obj, cfg_dim, _ = decode_archived(rec['config'])
            res_obj, res_dim, _ = decode_archived(rec['resolved'])
        except (ProtocolError, TypeError, ValueError, KeyError) as exc:
            raise ProtocolError(-32000, 'history.invalid', f'Saved history config or source is invalid: {exc}', job_id=jid) from exc

        if (cfg_dim != res_dim
                or cfg_dim != int(entry['dimension'])
                or clean_source['kind'] != entry['source_kind']
                or source_ref != entry['source_ref']
                or clean_source['label'] != entry['label']
                or rec.get('label') != entry['label']):
            raise ProtocolError(-32000, 'history.invalid', 'Saved history source or dimension disagrees with index.', job_id=jid)

        canon_cfg = cfg_obj.to_dict()
        canon_res = res_obj.to_dict()
        if rec.get('physics') is not None:
            from .query import preview_grid
            shape = preview_grid(canon_cfg)['actual_shape']
            grid = rec.get('grid_summary')
            if (not isinstance(grid, dict) or compact(grid.get('actual_shape')) != compact(shape)
                    or entry['actual_shape_json'] != compact(shape)):
                raise ProtocolError(-32000, 'history.invalid', '历史网格与算例或索引不一致。', job_id=jid)
        inlets = [float(rec['inlets_k'][0]), float(rec['inlets_k'][1])]
        expected_inlets = [float(canon_res['fluid_A']['T_in_K']), float(canon_res['fluid_B']['T_in_K'])]
        if inlets != expected_inlets:
            raise ProtocolError(
                -32000, 'history.invalid',
                'Saved inlets_k disagrees with resolved fluid inlet temperatures.',
                job_id=jid,
            )

        self._verify_chain(conn, attempt, rec, canon_cfg, canon_res, clean_source)
        return canon_cfg, canon_res, clean_source, inlets

    def parameters(self, *, job_id: str, row_version: int) -> dict[str, Any]:
        jid = _require_uuid(job_id, 'params.job_id')
        ver = _require_pos_int(row_version, 'params.row_version')
        conn = self._db()
        attempt = conn.execute('SELECT * FROM attempts WHERE job_id = ?', (jid,)).fetchone()
        if attempt is None:
            raise ProtocolError(-32000, 'history.not_found', 'History entry not found.', job_id=jid)
        entry = conn.execute('SELECT * FROM entries WHERE number = ?', (attempt['number'],)).fetchone()
        if entry is None or int(entry['row_version']) != ver:
            raise ProtocolError(-32000, 'history.conflict', 'History entry version mismatch.', job_id=jid)
        rec = _read_bounded_json(self.root, self.job_dir(attempt['session_id'], jid) / 'history.json')
        canon_cfg, canon_res, clean_source, _inlets = self._verify_record_binding(conn, entry, attempt, rec, jid=jid)
        grid_summary = rec.get('grid_summary')
        if grid_summary is not None and not isinstance(grid_summary, dict):
            raise ProtocolError(-32000, 'history.invalid', 'Saved history grid_summary is invalid.', job_id=jid)
        response = {
            'number': int(entry['number']),
            'job_id': jid,
            'label': clean_source['label'],
            'source': clean_source,
            'config': canon_cfg,
            'resolved': canon_res,
            'grid_summary': grid_summary,
        }
        if self.hx:
            response.update(physics_label=physics_label(canon_cfg), read_only=not canon_cfg['flags'].get('desktop_hx_v1', False),
                            config_sha256=_digest(canon_cfg))
        try:
            encoded = encode({'jsonrpc': '2.0', 'id': '0' * 256, 'result': response})
        except (ProtocolError, TypeError, ValueError) as exc:
            raise ProtocolError(-32000, 'history.invalid', f'Saved parameters response cannot be encoded: {exc}', job_id=jid) from exc
        if len(encoded) - 4 > MAX_FRAME - _FRAME_ID_MARGIN_BYTES:
            raise ProtocolError(-32000, 'history.invalid', 'Saved parameters response exceeds protocol frame limit.', job_id=jid)
        return response

    def field_pin_timeout(self):
        now = monotonic()
        for jid, (_, expiry) in tuple(self._field_pins.items()):
            if expiry <= now:
                self._release_pin(jid)
        return min((end - now for _, end in self._field_pins.values()), default=None)

    def _release_pin(self, jid):
        if pin := self._field_pins.pop(jid, None):
            pin[0].close()

    def revoke_authorization(self, job_id: str) -> None:
        if self.job_store is not None and _UUID_RE.fullmatch(job_id):
            self.job_store.require_archive(job_id)
        self._opening.pop(job_id, None)
        self._drop_authorization(job_id)

    def _drop_authorization(self, jid, expected=None):
        if expected is None or self._authorized.get(jid) is expected:
            self._authorized.pop(jid, None)
            self._release_pin(jid)

    def _authorize(self, snapshot, pins):
        jid = snapshot['job_id']
        self._drop_authorization(jid)
        self._authorized[jid] = snapshot
        archive = snapshot['_archive']
        archive['revoke'] = lambda: self._drop_authorization(jid, snapshot)
        if pins is not None:
            # Invalidate the overlap proof before closing the cached handles.
            # Each reader already owns its own handles when it tests this proof.
            live = Event()
            live.set()
            pins.callback(live.clear)
            end = monotonic() + FIELD_PIN_SECONDS
            archive['reuse_fields'] = lambda _: live.is_set() and monotonic() < end
            self._field_pins[jid] = (pins.pop_all(), end)
        while len(self._authorized) > MAX_AUTHORIZED_SNAPSHOTS:
            self._drop_authorization(next(iter(self._authorized)))

    def _archive_summary(self, attempt, record):
        """Use the index as the independent binding for both archive readers."""
        summary = record.get('terminal_summary')
        keys = ('state', 'updated_utc', 'result_id', 'case_id', 'run_id', 'result_sha256', 'metrics_sha256')
        if (not isinstance(summary, dict)
                or any(not isinstance(attempt[k], str) or not attempt[k] or summary.get(k) != attempt[k] for k in keys)
                or any(not _HEX64_RE.fullmatch(attempt[k]) for k in ('result_sha256', 'metrics_sha256'))):
            raise ProtocolError(-32000, 'result.invalid', '封存摘要与历史索引不一致。')
        sid = attempt['session_id']
        folder = self.job_dir(sid, attempt['job_id'])
        out = self.run_output_dir(sid, attempt['request_id'])
        with ExitStack() as pins:
            _pin_members(pins, self.root, self._root_final_path, out, ('run.json',))
            run = _read_bounded_json(self.root, out / 'run.json')
            if not isinstance(run, dict) or any(run.get(k) != attempt[k] for k in ('state', 'run_id', 'case_id', 'result_id')):
                raise ProtocolError(-32000, 'result.identity_mismatch', '执行记录与历史索引不一致。')
            child = _optional_record(self.root, folder / 'terminal.json')
            if child is not None:
                if child.get('state') != 'completed':
                    raise ProtocolError(-32000, 'result.invalid', '作业终态与封存记录不一致。')
                evidence = dict(summary, run_sha256=_sha256_file(self.root, out / 'run.json'))
                _check_output_digests(child.get('summary'), evidence)
        return summary

    def open_result(self, *, job_id: str, row_version: int, study_result_id=None, pin_fields=False) -> dict[str, Any]:
        if not isinstance(pin_fields, bool):
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Expected boolean.', path='params.pin_fields')
        with ExitStack() as pins:
            return self._open_result(job_id, row_version, study_result_id, pins, pin_fields and os.name == 'nt')

    def _open_result(self, job_id, row_version, study_result_id, pins, keep_pins):
        jid = _require_uuid(job_id, 'params.job_id')
        ver = _require_pos_int(row_version, 'params.row_version')
        # Revoke any stale authorization for this job before re-validating.
        if study_result_id is None:
            self.revoke_authorization(jid)
        self.retry_pending_seals(jid)
        conn = self._db()
        attempt = conn.execute('SELECT * FROM attempts WHERE job_id = ?', (jid,)).fetchone()
        if attempt is None:
            raise ProtocolError(-32000, 'history.not_found', 'History entry not found.', job_id=jid)
        entry = conn.execute('SELECT * FROM entries WHERE number = ?', (attempt['number'],)).fetchone()
        if entry is None or int(entry['row_version']) != ver:
            raise ProtocolError(-32000, 'history.conflict', 'History entry version mismatch.', job_id=jid)
        if entry['check_status'] == 'verifying':
            raise ProtocolError(-32000, 'result.not_ready', '历史封存待核验，请稍后重试。', job_id=jid)
        if attempt['state'] != 'completed':
            raise ProtocolError(-32000, 'result.not_ready', 'History entry is not in completed state.', job_id=jid)

        session_id = attempt['session_id']
        request_id = attempt['request_id']
        jdir = self.job_dir(session_id, jid)
        out_dir = self.run_output_dir(session_id, request_id)
        rec = _read_bounded_json(self.root, jdir / 'history.json')
        canon_cfg, canon_res, clean_source, inlets = self._verify_record_binding(conn, entry, attempt, rec, jid=jid)
        warnings_raw = rec.get('preflight_warnings', [])
        if not isinstance(warnings_raw, list):
            raise ProtocolError(-32000, 'history.invalid', 'Saved history preflight_warnings is invalid.', job_id=jid)
        grid_summary = rec.get('grid_summary')
        if grid_summary is not None and not isinstance(grid_summary, dict):
            raise ProtocolError(-32000, 'history.invalid', 'Saved history grid_summary is invalid.', job_id=jid)

        res_path = _ensure_local_subtree(self.root, out_dir / 'results.h5')
        met_path = _ensure_local_subtree(self.root, out_dir / 'metrics.json')
        _pin_members(pins, self.root, self._root_final_path, out_dir, ('results.h5', 'metrics.json'))
        summary = self._archive_summary(attempt, rec)
        metrics_sha = _sha256_file(self.root, met_path)
        if metrics_sha != attempt['metrics_sha256']:
            raise ProtocolError(-32000, 'result.invalid', 'Saved metrics.json digest disagrees with archive.', job_id=jid)
        metrics = _read_bounded_json(self.root, met_path)
        result_id = metrics.get('source_result_id') if isinstance(metrics, dict) else None
        if not isinstance(result_id, str) or not result_id:
            raise ProtocolError(-32000, 'result.invalid', 'Saved metrics is missing source_result_id.', job_id=jid)
        if result_id != attempt['result_id']:
            raise ProtocolError(-32000, 'result.identity_mismatch', 'Saved result_id disagrees with history index.', job_id=jid)
        if study_result_id is not None:
            if attempt['result_id'] != study_result_id:
                raise ProtocolError(-32000, 'result.invalid', 'The archived result changed.')
            return dict(session_id=session_id, request_id=request_id, result_id=result_id, config=canon_res,
                        case_id=attempt['case_id'], result_sha256=attempt['result_sha256'], metrics_sha256=metrics_sha)
        actual_sha = _sha256_file(self.root, res_path)
        if actual_sha != attempt['result_sha256']:
            raise ProtocolError(-32000, 'result.invalid', 'Saved results.h5 digest disagrees with recorded archive.', job_id=jid)
        header, perf = verified_archive_metrics(res_path, met_path, attempt, entry)
        _check_summary({'warnings': _result_warnings(header)}, summary)

        response = {
            'item': self._entry_summary(entry, qualification=perf.qualification,
                                        inlets=inlet_summary(canon_cfg, canon_res)),
            'result_sha256': actual_sha,
            'metrics_sha256': metrics_sha,
            'job_id': jid,
            'result_id': result_id,
            'session_id': session_id,
            'request_id': request_id,
            'config': canon_cfg,
            'resolved': canon_res,
            'inlets_k': inlets,
            'grid_summary': grid_summary,
            'preflight_warnings': warnings_raw,
            'warnings': summary['warnings'],
            'source': clean_source,
        }
        if self.hx:
            from .query import preview_grid
            response['grid'] = preview_grid(canon_cfg)
            item = response['item']
            item.update(physics_label=physics_label(canon_cfg), read_only=not canon_cfg['flags'].get('desktop_hx_v1', False))
            if not item['read_only']:
                evidence = solved_evidence(header, canon_res, rec['physics'], result_id)
                if evidence != summary.get('calibration_evidence'):
                    raise ProtocolError(-32000, 'result.invalid', '封存实验标定证据不匹配。')
                item['calibration_summary'] = evidence['overall']
                item['nu_only_applicability'] = False
                response['calibration_evidence'] = evidence
            elif header.metadata.get('calibration_evidence') or header.metadata['df_metadata']['mode'] != 'cfd_smooth':
                raise ProtocolError(-32000, 'result.invalid', '历史口径与执行记录不匹配。')
            elif co2 := _legacy_co2(header, canon_cfg):
                item['legacy_co2'] = co2
        # Verify the full JSON-RPC reply encodes cleanly (finite numbers, <= MAX_FRAME) BEFORE authorizing.
        try:
            encoded = encode({'jsonrpc': '2.0', 'id': '0' * 256, 'result': response})
        except (ProtocolError, TypeError, ValueError) as exc:
            raise ProtocolError(
                -32000, 'history.invalid',
                f'History open response failed frame validation: {exc}',
                job_id=jid,
            ) from exc
        if len(encoded) - 4 > MAX_FRAME - _FRAME_ID_MARGIN_BYTES:
            raise ProtocolError(
                -32000, 'history.invalid',
                'History open response exceeds protocol frame budget.',
                job_id=jid,
            )

        # Publish read-only authorization ONLY after every check and frame validation succeed.
        snapshot = {
            'job_id': jid,
            'route': attempt['route'],
            'state': 'completed',
            'outputs': {'result': str(res_path), 'metrics': str(met_path)},
            '_archive': {
                'root': self.root,
                'root_final_path': self._root_final_path,
                'session_id': session_id,
                'request_id': request_id,
                'result_id': result_id,
                'result_sha256': actual_sha,
                'metrics_sha256': metrics_sha,
            },
        }
        self._authorize(snapshot, pins if keep_pins else None)
        return response

    def authorized_snapshot(self, job_id: str) -> dict[str, Any] | None:
        hit = self._authorized.get(job_id)
        if hit is not None:
            self._authorized.move_to_end(job_id)
        return hit

    def resume_check(self, job_id: str, row_version: int) -> dict[str, Any]:
        with ExitStack() as pins:
            return self._check_resume(job_id, row_version, pins)

    def _check_resume(self, job_id, row_version, pins):
        jid = _require_uuid(job_id, 'params.job_id')
        ver = _require_pos_int(row_version, 'params.row_version')
        self.retry_pending_seals(jid)
        conn = self._db()
        attempt = conn.execute('SELECT * FROM attempts WHERE job_id = ?', (jid,)).fetchone()
        if attempt is None:
            raise ProtocolError(-32000, 'history.not_found', 'History entry not found.', job_id=jid)
        entry = conn.execute('SELECT * FROM entries WHERE number = ?', (attempt['number'],)).fetchone()
        if entry is None or entry['row_version'] != ver:
            raise ProtocolError(-32000, 'history.conflict', 'History entry version mismatch.', job_id=jid)

        def deny(*keys, reason=_CHANGED):
            return dict(allowed=False, reason=reason, mismatches=list(keys), job_id=jid,
                        number=entry['number'], checkpoint_phase=None)

        if (entry['check_reason'] == 'seal_pending' or attempt['state'] != 'paused' or entry['state'] != 'paused' or entry['last_paused_job_id'] != jid
                or entry['current_job_id'] != jid or attempt['route'] not in ('run.full', 'run.resume')):
            return deny('state', reason='该条目不是当前可继续的暂停检查点。')
        if conn.execute(
            "SELECT 1 FROM attempts WHERE number = ? AND state IN ('pending', 'submitted', 'running', 'lost')",
            (attempt['number'],),
        ).fetchone():
            return deny('active_attempt', reason='该算例已有进行中的计算尝试。')

        field = 'fingerprint'
        try:
            sid = attempt['session_id']
            folder = self.job_dir(sid, jid)
            _pin_members(pins, self.root, self._root_final_path, folder, ('history.json', 'terminal.json', 'events.jsonl'))
            rec = _read_bounded_json(self.root, folder / 'history.json')
            if self.hx != bool(rec['config']['flags'].get('desktop_hx_v1')):
                return deny('desktop_physics', reason='历史原口径仅可回放，请复制为新草稿。')
            for saved in (json.loads(attempt['build_fingerprint_json']), json.loads(entry['build_fingerprint_json']),
                          rec.get('build_fingerprint')):
                mismatches = compare_build_fingerprints(saved, self.build_fingerprint)
                if (sid == self.session_id and mismatches == ['engine_commit.unverified']
                        and saved == self.build_fingerprint):
                    mismatches = []
                if mismatches:
                    return deny(*mismatches, reason=_DIFFERENT)
                if saved.get('digest') != _digest({k: v for k, v in saved.items() if k != 'digest'}):
                    return deny('fingerprint.digest', reason=_DIFFERENT)
            field = 'history.config'
            _, resolved, _, _ = self._verify_record_binding(conn, entry, attempt, rec, jid=jid)
            if attempt['cpu_limit'] > available_threads():
                return deny('cpu_limit', reason='当前可用线程不足，已保留暂停点。')
            summary = rec['terminal_summary']
            field = 'terminal.state'
            if summary['state'] != 'paused' or _read_bounded_json(self.root, folder / 'terminal.json')['state'] != 'paused':
                return deny(field)
            field = 'lifecycle.state'
            last, _, _ = _lifecycle(folder / 'events.jsonl', jid)
            if last.get('state') != 'paused':
                return deny(field)

            field = 'checkpoint_meta'
            meta = json.loads(attempt['checkpoint_meta_json'])
            out = self.run_output_dir(sid, attempt['request_id'])
            _pin_members(pins, self.root, self._root_final_path, out, _CHECKPOINT_FILES)
            hashes = {}
            for name, key in _CHECKPOINT_FILES.items():
                hashes[key] = _sha256_file_raw(out / name)
                if not meta.get(key) or hashes[key] != meta[key]:
                    return deny('tampered.' + key)
            field = 'run.state'
            run = _read_bounded_json(self.root, out / 'run.json')
            if (type(run.get('requested_cpu_threads')) is not int
                    or run['requested_cpu_threads'] != attempt['cpu_limit']
                    or run.get('checkpoint_interval_s') != attempt['checkpoint_interval_s']):
                return deny('run.resources')
            if run['state'] != 'paused':
                return deny(field)
            for key in ('case_id', 'run_id'):
                if not attempt[key] or attempt[key] != run.get(key) or summary.get(key) != attempt[key]:
                    return deny(key)
            if run.get('checkpoint_build') != self.build_fingerprint['solver_build_id']:
                return deny('checkpoint_build', reason=_DIFFERENT)
            field = 'checkpoint.invalid'
            evidence = _checkpoint_evidence(out, hashes)
            for key, value in evidence.items():
                if meta.get(key) != value or summary['checkpoint_meta'].get(key) != value:
                    return deny(key, reason=_DIFFERENT if key == 'checkpoint_build' else _CHANGED)
            if (evidence['checkpoint_build'] != run['checkpoint_build']
                    or evidence['checkpoint_build'] != self.build_fingerprint['solver_build_id']):
                return deny('checkpoint_build', reason=_DIFFERENT)
            if type(run.get('checkpoint_phase')) is not int or evidence['checkpoint_phase'] != run['checkpoint_phase']:
                return deny('checkpoint_phase')
            if evidence['dimension'] != entry['dimension']:
                return deny('dimension')
            if evidence['config_sha256'] != _digest(resolved):
                return deny('config_sha256')
        except ProtocolError as exc:
            if exc.data['code'] == 'history.missing':
                return deny('missing.file', reason=_MISSING)
            return deny('path' if exc.data['code'] == 'history.path_invalid' else field)
        except FileNotFoundError:
            return deny('missing.file', reason=_MISSING)
        except Exception:
            # Malformed arrays, model references or headers must not disclose filesystem paths.
            return deny(field)
        return dict(allowed=True, reason='', mismatches=[], job_id=jid, number=entry['number'],
                    checkpoint_phase=run['checkpoint_phase'])

    def _check_cancel_run(self, pins, out, run, outputs, requested):
        """Check published outputs even if the parent did not record the child exit."""
        from tm1.applications.recovery import RUN_FILES, check_run_case
        from tm1.file_io.case_io import load_case_header

        if not all(isinstance(run[k], str) and run[k] for k in ('case_id', 'run_id')):
            raise ValueError('Missing run identifiers')
        for role, path in outputs.items():
            member = out / RUN_FILES[role]
            if Path(path) != member:
                raise ValueError('Unexpected output path')
            _require_local_regular_file(self.root, member)
        manifest = out / RUN_FILES['case_manifest']
        payload = out / RUN_FILES['case']
        if ({'case_manifest', 'case', 'checkpoint'} & outputs.keys()
                or os.path.lexists(manifest) or os.path.lexists(payload)):
            from yaml import YAMLError

            _pin_members(pins, self.root, self._root_final_path, out, (manifest.name, payload.name))
            try:
                header = load_case_header(manifest, payload)
            except YAMLError as exc:
                raise ValueError('Invalid case manifest') from exc
            check_run_case(run, header.case_id)
        if run['state'] == 'cancelled':
            if requested > _timestamp(run['updated_utc']):
                raise ValueError('Run stopped before cancellation')
            if 'result_id' not in run and 'result' not in outputs and 'metrics' not in outputs:
                return
        # The child can see cancellation after it publishes the result and metrics.
        if run['state'] not in ('cancelled', 'completed') or not {'result', 'metrics'} <= outputs.keys():
            raise ValueError('Invalid cancellation outputs')
        _pin_members(pins, self.root, self._root_final_path, out, ('results.h5', 'metrics.json'))
        result, _ = _verified_outputs(out / 'results.h5', out / 'metrics.json')
        if (result.case_id != run['case_id'] or result.result_id != run['result_id']
                or result.run_status['converged'] is not run['converged']):
            raise ProtocolError(-32000, 'history.invalid', '取消记录与执行结果不一致。')

    def _verified_stop(self, record, stamp, state, terminal_sha=None):
        """Recreate a stopped job from the parent log, child outcome and run record."""
        sid = record['session_id']
        folder = self.job_dir(sid, record['job_id'])
        out = self.run_output_dir(sid, record['request_id'])
        with ExitStack() as pins:
            _pin_members(pins, self.root, self._root_final_path, folder, ('terminal.json',))
            child = _read_bounded_json(self.root, folder / 'terminal.json')
            last, warnings, cancellation = self._seal_events(record, stamp)
            digest = terminal_digest(child)
            if child['state'] != state or (terminal_sha is not None and terminal_sha != digest):
                raise ValueError('Conflicting child outcome')
            if last.get('state') in TERMINAL and terminal_digest(last) != digest:
                raise ValueError('Conflicting job outcomes')
            if state == 'cancelled':
                # A crash or a locked terminal file can leave the parent without an exit status.
                if last.get('state') == 'cancelled':
                    if type(last['exit_code']) is not int or last['exit_code'] != 0:
                        raise ValueError('Invalid child exit status')
                    limit = _timestamp(last['ended_utc'])
                elif (last.get('state') in ('submitted', 'running', 'lost')
                      and last.get('ended_utc') is None and last.get('exit_code') is None):
                    limit = _timestamp(stamp)
                else:
                    raise ValueError('Invalid parent state')
                phase, requested = cancellation or (None, None)
                if (not requested or requested > limit or not isinstance(child['outputs'], dict)
                        or (phase != 'running' and child['outputs'])
                        or child['summary'] != {} or child['error'] is not None):
                    raise ProtocolError(-32000, 'history.invalid', '取消事件与作业终态不一致。')
            info = {}
            if 'run' in child['outputs']:
                _pin_members(pins, self.root, self._root_final_path, out, ('run.json',))
                run = _read_bounded_json(self.root, out / 'run.json')
                if Path(child['outputs']['run']) != out / 'run.json' or _timestamp(run['updated_utc']) > _timestamp(stamp):
                    raise ValueError('Invalid run record')
                if state == 'cancelled':
                    self._check_cancel_run(pins, out, run, child['outputs'], requested)
                elif run['state'] != state:
                    raise ValueError('Conflicting run outcome')
                info = {k: run[k] for k in ('case_id', 'run_id')}
            elif _optional_record(self.root, out / 'run.json') is not None or child['outputs']:
                raise ValueError('Missing run output')
            return _terminal_summary(dict(child, warnings=warnings), info, stamp)

    def _cancel_summary(self, record, prior, stamp):
        actual = self._verified_stop(record, stamp, 'cancelled')
        if 'terminal_summary' in record:
            _check_existing_seal(record['terminal_summary'], actual)
        if prior is not None:
            self._check_cancel_index(prior, actual)
        return actual

    def _check_cancel_index(self, prior, actual, *, provisional=False):
        if provisional:
            # The pending timestamp is a placeholder. Check every other field.
            actual = dict(actual, updated_utc=prior['updated_utc'])
        fields = ('state', 'updated_utc', 'case_id', 'run_id', 'result_id', 'result_sha256',
                  'metrics_sha256', 'error_code', 'error_message')
        _check_summary({k: prior[k] for k in fields}, actual, partial=True)
        if prior['checkpoint_meta_json'] is not None:
            raise ValueError('Unexpected checkpoint on a cancelled attempt')
        entry = self._db().execute('SELECT * FROM entries WHERE number=?', (prior['number'],)).fetchone()
        if entry['current_job_id'] == prior['job_id']:
            _check_summary(_indexed_summary(prior, entry), actual, partial=True)

    def _verified_summary(self, record, prior):
        """Check the state before using it to select the evidence for a rebuild."""
        saved = record.get('terminal_summary')
        sid, jid = record['session_id'], record['job_id']
        folder = self.job_dir(sid, jid)
        out = self.run_output_dir(sid, record['request_id'])
        committed = prior is not None and prior['state'] in TERMINAL
        stamp = prior['updated_utc'] if committed else utc_now()
        if 'terminal_summary' in record:
            state = saved['state']
            if state not in TERMINAL:
                raise ProtocolError(-32000, 'history.invalid', '无效的作业终态。')
            if committed:
                _check_summary({k: prior[k] for k in ('state', 'updated_utc')}, saved)
            if state == 'cancelled':
                return self._cancel_summary(record, prior, saved['updated_utc'])
            if state != 'completed':
                child = _optional_record(self.root, folder / 'terminal.json')
                run = _optional_record(self.root, out / 'run.json')
                last, warnings, _ = self._seal_events(record, saved['updated_utc'])
                if ((child is not None and child['state'] != state)
                        or (last.get('state') in TERMINAL and last['state'] != state) or saved['warnings'] != warnings
                        or (run is not None and run['state'] in TERMINAL and run['state'] != state)):
                    raise ProtocolError(-32000, 'history.invalid', '封存终态与作业记录不一致。')
                return saved
            if not committed:
                self._seal_events(record, saved['updated_utc'])
        else:
            # Missing child evidence must not turn a recorded cancellation into an interruption.
            if committed and prior['state'] == 'cancelled':
                return self._cancel_summary(record, prior, stamp)
            if (folder / 'events.jsonl').is_file():
                last, _, _ = self._seal_events(record, stamp)
                if last.get('state') == 'cancelled':
                    return self._cancel_summary(record, prior, stamp)
        proof = Settlement(self, record)
        with proof.pins:
            proof.verify()
            if proof.info is None:
                run = _optional_record(self.root, out / 'run.json')
                child_state = (proof.terminal or {}).get('state')
                run_state = (run or {}).get('state')
                if child_state == 'cancelled' or run_state == 'cancelled':
                    return self._cancel_summary(record, prior, stamp)
                if saved is not None or run_state == 'completed':
                    raise ProtocolError(-32000, 'history.invalid', '缺少已完成作业的终态证据。')
                if not committed and child_state == run_state == 'failed':
                    return self._verified_stop(record, stamp, 'failed')
                return None
            summary = saved if saved is not None else _terminal_summary(proof.terminal, proof.info, stamp)
            actual = proof.check(record, summary, terminal_digest(proof.terminal))
            if saved is not None and compact(saved) != compact(actual):
                raise ProtocolError(-32000, 'result.invalid', '封存摘要与计算结果不一致。')
            return actual

    def rebuild(self) -> dict[str, Any]:
        """Rebuild history.sqlite3 from per-attempt history.json and visibility.json records."""
        # A failed verification must also revoke live exports and cached field access.
        if self.job_store is not None:
            self.job_store.require_archive_all()
        self._opening.clear()
        for jid in tuple(self._authorized):
            self._drop_authorization(jid)
        if self._conn is not None:
            self.retry_pending_seals()
            if self._conn.execute('SELECT 1 FROM pending_seals LIMIT 1').fetchone():
                raise ProtocolError(-32000, 'history.invalid', '历史封存仍待核验，已保留原索引。')
        prior_db_vis: dict[str, tuple[bool, int]] = {}
        prior_intent_vis: dict[str, tuple[bool, int]] = {}
        if self._conn is not None:
            try:
                for row in self._conn.execute('SELECT root_job_id, hidden, row_version FROM entries').fetchall():
                    prior_db_vis[row['root_job_id']] = (bool(row['hidden']), int(row['row_version']))
                for row in self._conn.execute(
                    'SELECT root_job_id, target_hidden, target_row_version FROM hidden_intents',
                ).fetchall():
                    prior_intent_vis[row['root_job_id']] = (bool(row['target_hidden']), int(row['target_row_version']))
            except sqlite3.DatabaseError:
                prior_db_vis.clear()
                prior_intent_vis.clear()

        records: list[dict[str, Any]] = []
        vis_map: dict[str, tuple[bool, int]] = {}
        skipped = 0
        if self.runs_dir.is_dir():
            for sdir in sorted(self.runs_dir.iterdir()):
                if not sdir.is_dir() or _is_reparse_or_symlink(sdir) or _SESSION_RE.fullmatch(sdir.name) is None:
                    continue
                jroot = sdir / 'jobs'
                if not jroot.is_dir() or _is_reparse_or_symlink(jroot):
                    continue
                for jdir in sorted(jroot.iterdir()):
                    if not jdir.is_dir() or _is_reparse_or_symlink(jdir) or _UUID_RE.fullmatch(jdir.name) is None:
                        continue
                    hpath = jdir / 'history.json'
                    if hpath.exists() or _is_reparse_or_symlink(hpath):
                        with ExitStack() as pins:
                            _pin_members(pins, self.root, self._root_final_path, jdir, ('history.json', 'job.json'))
                            rec = _read_bounded_json(self.root, hpath)
                        _resources(rec)
                        if (rec.get('job_id') != jdir.name or rec.get('session_id') != sdir.name
                                or type(rec.get('number')) is not int or rec['number'] < 1
                                or type(rec.get('attempt_no')) is not int or rec['attempt_no'] < 1):
                            raise ProtocolError(-32000, 'history.invalid', 'Invalid history record identity.')
                        _require_uuid(rec.get('root_job_id'), 'root_job_id')
                        _require_uuid(rec.get('request_id'), 'request_id')
                        records.append(rec)
                    vpath = jdir / 'visibility.json'
                    parsed_vis = _read_visibility_file(self.root, vpath, jdir.name)
                    if parsed_vis is not None:
                        vis_map[jdir.name] = parsed_vis

        recovered = {}
        prior = {r['job_id']: r for r in self._conn.execute('SELECT * FROM attempts')} if self._conn else {}
        for rec in records:
            jid = rec['job_id']
            row = prior.pop(jid, None)
            if row is not None:
                entry = self._conn.execute('SELECT * FROM entries WHERE number = ?', (row['number'],)).fetchone()
                if entry is None:
                    raise ProtocolError(-32000, 'history.invalid', 'Missing history entry.')
                self._verify_record_binding(self._conn, entry, row, rec, jid=jid)
            try:
                terminal = self._verified_summary(rec, row)
                if terminal and compact(rec.get('terminal_summary')) != compact(terminal):
                    recovered[jid] = terminal
                if row is not None and (row['state'] == 'completed' or (terminal or {}).get('state') == 'completed'):
                    _check_verified_index(row, entry, terminal or {})
            except _SEAL_ERRORS as exc:
                raise ProtocolError(-32000, 'history.invalid', '无法核对历史终态与指标，已保留原索引。') from exc
        if prior:
            raise ProtocolError(-32000, 'history.invalid', 'A recorded submission is missing. The index was preserved.')

        # Group by logical number preserving original numbering and verify ALL visibility evidence
        # BEFORE creating or replacing the database so conflicts leave the prior DB untouched.
        records.sort(key=lambda r: (int(r['number']), int(r['attempt_no'])))
        by_num: dict[int, list[dict[str, Any]]] = {}
        for rec in records:
            by_num.setdefault(int(rec['number']), []).append(rec)

        all_roots = (
            set(prior_db_vis)
            | set(prior_intent_vis)
            | set(vis_map)
            | {group[0]['root_job_id'] for group in by_num.values()}
        )
        merged_vis: dict[str, tuple[bool, int]] = {
            rid: _merge_visibility(rid, prior_db_vis.get(rid), prior_intent_vis.get(rid), vis_map.get(rid))
            for rid in all_roots
        }

        tmp_db = self.v1_dir / f'history.rebuild-{uuid4().hex[:8]}.sqlite3'
        new_conn = sqlite3.connect(str(tmp_db), isolation_level=None)
        new_conn.row_factory = sqlite3.Row
        try:
            new_conn.execute('PRAGMA journal_mode = DELETE')
            new_conn.execute('PRAGMA synchronous = FULL')
            new_conn.execute('BEGIN IMMEDIATE')
            _init_schema(new_conn)

            for num, group in sorted(by_num.items()):
                root_rec = group[0]
                root_id = root_rec['root_job_id']
                hidden, rver = merged_vis.get(root_id, (False, 1))
                cfg = root_rec['config']
                dim = 3 if int(cfg['solver']['Nz']) >= 2 else 2
                shape = (root_rec.get('grid_summary') or {}).get('actual_shape')
                if not shape:
                    s = cfg['solver']
                    shape = [s['Nx'], s['Ny'], s['Nz']] if dim == 3 else [s['Nx'], s['Ny']]
                src = root_rec['source']
                _, src_ref = _sanitize_source(src)

                current_job_id = root_id
                last_paused_job_id = None
                entry_state = 'interrupted'
                q_val = q_unit = q_status = converged = phys = app = design = None
                latest_fp = root_rec['build_fingerprint']
                updated_utc = root_rec['created_utc']

                for rec in group:
                    frozen = _resources(rec)
                    tsum = recovered.get(rec['job_id'], rec.get('terminal_summary')) or {}
                    st = tsum.get('state') or 'interrupted'
                    if st == 'completed':
                        current_job_id = rec['job_id']
                        last_paused_job_id = None
                        entry_state = 'completed'
                        q_val, q_unit, q_status = tsum.get('q_value'), tsum.get('q_unit'), tsum.get('q_status')
                        converged = None if tsum.get('converged') is None else int(bool(tsum['converged']))
                        phys, app, design = tsum.get('physical'), tsum.get('applicability'), tsum.get('design')
                        latest_fp = rec['build_fingerprint']
                    elif st == 'paused':
                        current_job_id = rec['job_id']
                        last_paused_job_id = rec['job_id']
                        entry_state = 'paused'
                        latest_fp = rec['build_fingerprint']
                    elif last_paused_job_id is None:
                        entry_state = st
                    updated_utc = tsum.get('updated_utc') or rec['created_utc']

                    new_conn.execute(
                        '''INSERT INTO attempts (
                            job_id, root_job_id, parent_job_id, number, attempt_no,
                            request_id, idempotency_key, request_digest, session_id,
                            route, cpu_limit, checkpoint_interval_s, state, created_utc, updated_utc,
                            case_id, run_id, result_id, result_sha256, metrics_sha256, checkpoint_meta_json,
                            build_fingerprint_json, error_code, error_message
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (
                            rec['job_id'], root_id, rec.get('parent_job_id'), num, int(rec['attempt_no']),
                            rec['request_id'], rec['idempotency_key'], rec['request_digest'], rec['session_id'],
                            rec['route'], frozen['cpu_limit'], frozen['checkpoint_interval_s'], st,
                            rec['created_utc'], updated_utc, tsum.get('case_id'), tsum.get('run_id'),
                            tsum.get('result_id'), tsum.get('result_sha256'), tsum.get('metrics_sha256'),
                            compact(tsum['checkpoint_meta']) if tsum.get('checkpoint_meta') is not None else None,
                            compact(rec['build_fingerprint']), tsum.get('error_code'), tsum.get('error_message'),
                        ),
                    )

                new_conn.execute(
                    '''INSERT INTO entries (
                        number, root_job_id, current_job_id, last_paused_job_id, latest_attempt_no,
                        created_utc, updated_utc, label, source_kind, source_ref,
                        dimension, topology, fluid_a, fluid_b, actual_shape_json,
                        q_value, q_unit, q_status, converged, physical_status, applicability_status,
                        design_status, state, hidden, row_version, build_fingerprint_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (
                        num, root_id, current_job_id, last_paused_job_id, int(group[-1]['attempt_no']),
                        root_rec['created_utc'], updated_utc, root_rec['label'], src['kind'], src_ref,
                        dim, cfg['geometry']['tpms'], cfg['fluid_A']['type'], cfg['fluid_B']['type'],
                        compact(shape), q_val, q_unit, q_status, converged, phys, app, design,
                        entry_state, int(hidden), rver, compact(latest_fp),
                    ),
                )
                entry = new_conn.execute('SELECT * FROM entries WHERE number = ?', (num,)).fetchone()
                for rec in group:
                    attempt = new_conn.execute('SELECT * FROM attempts WHERE job_id = ?', (rec['job_id'],)).fetchone()
                    self._verify_record_binding(new_conn, entry, attempt, rec, jid=rec['job_id'])
                    if rec['job_id'] in recovered:
                        path = self.job_dir(rec['session_id'], rec['job_id']) / 'history.json'
                        self._publish_seal(path, rec, recovered[rec['job_id']])
            new_conn.execute('COMMIT')
            new_conn.close()
            self._replace_index(tmp_db)
        except Exception as exc:
            new_conn.close()
            try:
                tmp_db.unlink()
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise ProtocolError(-32000, 'history.unavailable', '历史文件暂不可用，请稍后重试重建。') from exc
            raise
        return {'entries': len(by_num), 'attempts': len(records), 'skipped': skipped}

    def _replace_index(self, tmp_db):
        # Preserve the prior database before the atomic swap.
        if self.db_path.exists():
            _require_local_regular_file(self.root, self.db_path)
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            backup = self.v1_dir / f'history.sqlite3.backup-{stamp}'
            # A copy keeps the original index in place until the atomic swap.
            with backup.open('xb') as dst, self.db_path.open('rb') as src:
                while block := src.read(1 << 20):
                    dst.write(block)
                dst.flush()
                os.fsync(dst.fileno())
        had_index = self._conn is not None
        if had_index:
            self._conn.close()
            self._conn = None
        try:
            os.replace(tmp_db, self.db_path)
        except OSError:
            if had_index:
                self._conn = self._open_db(self.db_path)
            raise
        self._conn = self._open_db(self.db_path)


class Settlement(HistoryStore):
    """Verify a finished child before the service exposes a terminal snapshot."""

    def __init__(self, store, row):
        self.root, self.runs_dir, self._root_final_path = store.root, store.runs_dir, store._root_final_path
        self.row = dict(row)
        self.hx = store.hx
        self.pins = ExitStack()
        self.info = self.header = None
        self.partial = {}
        self.terminal = None

    def capture(self):
        """Retain evidence for a later retry without trusting an incomplete read."""
        try:
            self.verify()
        except _SEAL_ERRORS:
            if not isinstance(self.terminal, dict) or self.terminal.get('state') not in ('completed', 'paused'):
                return
            binding = self.terminal.get('summary')
            if not isinstance(binding, dict):
                return
            if any(key in binding for key in _OUTPUT_DIGESTS):
                self.partial = {k: binding[k] for k in ('result_sha256', 'metrics_sha256')
                                if isinstance(binding.get(k), str) and _HEX64_RE.fullmatch(binding[k])}
            else:
                self.partial = self._extract_run_summary(
                    self.row['session_id'], self.row['request_id'], self.state, self.converged)

    def verify(self):
        sid, rid = self.row['session_id'], self.row['request_id']
        folder = self.job_dir(sid, self.row['job_id'])
        try:
            _pin_members(self.pins, self.root, self._root_final_path, folder, ('terminal.json',))
        except ProtocolError as exc:
            if exc.data['code'] == 'history.missing':
                return
            raise
        self.terminal = terminal = _read_bounded_json(self.root, folder / 'terminal.json')
        self.state = terminal['state']
        self.converged = terminal.get('summary', {}).get('converged')
        if self.state not in ('completed', 'paused'):
            return
        folder = self.run_output_dir(sid, rid)
        members = ('run.json', 'results.h5', 'metrics.json') if self.state == 'completed' else _CHECKPOINT_FILES
        _pin_members(self.pins, self.root, self._root_final_path, folder, members)
        info = self._extract_run_summary(sid, rid, self.state, self.converged)
        if self.state == 'completed':
            # The terminal and the metrics can change together before the first seal.
            _check_output_digests(terminal['summary'], info)
            self.header, _ = _verified_outputs(folder / 'results.h5', folder / 'metrics.json', info)
        self.info = info

    def check(self, record, summary, terminal_sha):
        if self.info is None or terminal_digest(self.terminal) != terminal_sha:
            raise ProtocolError(-32000, 'result.invalid', '计算终态与结算记录不一致。')
        actual = _terminal_summary(self.terminal, self.info, summary['updated_utc'])
        actual['warnings'] = _result_warnings(self.header) if self.state == 'completed' else []
        if self.state == 'paused':
            if not actual['checkpoint_meta'] or actual['checkpoint_meta']['config_sha256'] != _digest(record['resolved']):
                raise ProtocolError(-32000, 'result.invalid', '缺少暂停检查点证据。')
        else:
            out = self.run_output_dir(self.row['session_id'], self.row['request_id'])
            run = _read_bounded_json(self.root, out / 'run.json')
            if (not actual['result_sha256'] or not actual['metrics_sha256'] or not actual['result_id']
                    or run['state'] != 'completed' or not actual['run_id']
                    or any(actual[k] != run[k] for k in ('case_id', 'run_id', 'result_id'))
                    or run['converged'] is not actual['converged']
                    or self.header.case_id != actual['case_id'] or self.header.result_id != actual['result_id']
                    or self.header.run_status['converged'] is not actual['converged']
                    or any(Path(self.terminal['outputs'][role]) != out / name for role, name in (
                        ('result', 'results.h5'), ('metrics', 'metrics.json'), ('run', 'run.json')))):
                raise ProtocolError(-32000, 'result.invalid', '计算结果或指标与终态记录不一致。')
            if record.get('physics') is not None:
                grid = self.header.grid
                shape = [len(grid['d' + axis]) for axis in grid['axis_order']]
                if compact(record['grid_summary']['actual_shape']) != compact(shape):
                    raise ProtocolError(-32000, 'result.invalid', '封存网格与计算结果不一致。')
                evidence = solved_evidence(self.header, record['resolved'], record['physics'], actual['result_id'])
                if (run['desktop_hx_v1']['prepared_sha256'] != record['physics']['evidence_sha256']
                        or run['desktop_hx_v1']['solved_sha256'] != evidence['overall']['evidence_sha256']
                        or run['desktop_hx_v1']['resources_sha256'] != evidence['resources_sha256']):
                    raise ProtocolError(-32000, 'result.invalid', '标定证据与执行记录不一致。')
                actual.update(calibration_evidence=evidence, nu_only_applicability=False)
        _check_summary(summary, actual, partial=True)
        return actual


class HistoryRead(HistoryStore):
    """Run one query with a private read-only connection and no mutable service state."""

    def __init__(self, store, method, params):
        self.index = store._index_revision(store._db())
        self.method = method
        self.params = params
        self.root, self._root_final_path = store.root, store._root_final_path
        self.db_path, self.runs_dir = store.db_path, store.runs_dir
        self.hx, self.session_id = store.hx, store.session_id
        self.build_fingerprint = store.build_fingerprint
        self._conn = None
        self.pending = None
        self.pins = None
        self.jid = params.get('job_id')
        self.prior = None
        if self.jid is not None:
            jid = _require_uuid(self.jid, 'params.job_id')
            self.prior = store._authorized.get(jid)
            if method == 'history.open':
                store.revoke_authorization(jid)
                store._opening[jid] = self

    def revoke_authorization(self, job_id):
        # The service handles failures after it checks the original identity.
        pass

    def retry_pending_seals(self, job_id=None):
        # The service retries on the writer before it creates this read-only snapshot.
        pass

    def _authorize(self, snapshot, pins):
        self.pending = snapshot
        if pins is not None:
            self.pins = pins.pop_all()

    def execute(self, handler):
        _ensure_local_subtree(self.root, self.db_path)
        for suffix in ('-journal', '-wal', '-shm'):
            if _is_reparse_or_symlink(self.db_path.with_name(self.db_path.name + suffix)):
                raise ProtocolError(-32000, 'history.path_invalid', 'Invalid database sidecar.')
        self._conn = sqlite3.connect(self.db_path.as_uri() + '?mode=ro', uri=True, isolation_level=None)
        try:
            self._conn.execute('PRAGMA query_only=ON')
            self._conn.row_factory = sqlite3.Row
            return handler(SimpleNamespace(history=self), **self.params)
        finally:
            self._conn.close()
            self._conn = None

    def finish(self, store, success):
        try:
            if self.method == 'history.open':
                if store._opening.get(self.jid) is self:
                    del store._opening[self.jid]
                else:
                    # Reply to the verified read but never restore an invalidated authorization.
                    self.pending = None
            if not success:
                if (self.method == 'history.report_facts' and self.jid not in store._opening
                        and store._authorized.get(self.jid) is self.prior):
                    store.revoke_authorization(self.jid)
                return
            conn = store._db()
            if self.jid is not None:
                row = conn.execute(
                    'SELECT e.row_version FROM entries e JOIN attempts a ON a.number=e.number WHERE a.job_id=?',
                    (self.jid,),
                ).fetchone()
                if not row or row[0] != self.params['row_version']:
                    raise ProtocolError(-32000, 'history.conflict', 'The history row changed during verification.')
            elif self.index != store._index_revision(conn):
                raise ProtocolError(-32000, 'history.conflict', 'The history index changed during verification.')
            if self.pending is not None:
                store._authorize(self.pending, self.pins)
        finally:
            if self.pins is not None:
                self.pins.close()


def history_submit(service, **params):
    return service.history.submit(service, **params)


def history_list(service, *, visibility, limit=DEFAULT_PAGE_LIMIT, cursor=None):
    return service.history.list_entries(visibility=visibility, limit=limit, cursor=cursor)


def history_batch(service, *, job_ids):
    return service.history.batch(job_ids)


def history_lookup(service, *, request_id):
    return service.history.lookup(request_id)


def history_open(service, *, job_id, row_version, pin_fields=False):
    return service.history.open_result(job_id=job_id, row_version=row_version, pin_fields=pin_fields)


def history_parameters(service, *, job_id, row_version):
    return service.history.parameters(job_id=job_id, row_version=row_version)


def history_set_hidden(service, *, job_id, hidden, row_version):
    return service.history.set_hidden(job_id=job_id, hidden=hidden, row_version=row_version)


def history_resume_check(service, *, job_id, row_version):
    return service.history.resume_check(job_id, row_version)


def history_rebuild(service):
    return service.history.rebuild()
