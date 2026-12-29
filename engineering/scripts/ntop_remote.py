"""Standalone HTTP bridge and CLI client for remote headless nTopCL builds.

Uses only the Python standard library so a single file copy runs directly on a
Windows workstation hosting nTop Automate (`ntopcl.exe`) without installing tm1.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
from http import HTTPStatus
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
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen
import uuid
import zipfile

PROTOCOL_VERSION = 'tm1.ntop-remote/1'
DEFAULT_PORT = 8765
DEFAULT_TIMEOUT_S = 1800
DEFAULT_MAX_UPLOAD_BYTES = 512 << 20
DEFAULT_KEEP_JOBS = 20


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _is_safe_filename(name: str, *, suffix: str = '') -> bool:
    if not name or name in ('.', '..') or name.startswith('.') or '..' in name:
        return False
    if any(ch in name for ch in '/\\:\x00\r\n\t'):
        return False
    if suffix and not name.lower().endswith(suffix.lower()):
        return False
    return True


def _resolve_template(templates_dir: Path, name: str) -> Path:
    if not _is_safe_filename(name, suffix='.ntop'):
        raise ValueError(f'Invalid template name: {name!r}')
    root = templates_dir.resolve()
    candidate = (root / name).resolve()
    if candidate.parent != root or not candidate.is_file():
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


def _list_templates(templates_dir: Path) -> list[dict[str, Any]]:
    root = templates_dir.resolve()
    if not root.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_file() and _is_safe_filename(entry.name, suffix='.ntop'):
            stat = entry.stat()
            rows.append({
                'name': entry.name,
                'bytes': stat.st_size,
                'sha256': _sha256_file(entry),
                'mtime_utc': datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            })
    return rows


def _extract_zip_safely(zip_bytes: bytes, dest_dir: Path, *, max_uncompressed_bytes: int) -> list[str]:
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    total_size = 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace('\\', '/')
            if rel.startswith('/') or rel.startswith('../') or '/../' in f'/{rel}':
                raise ValueError(f'Zip entry escapes target directory: {info.filename!r}')
            if info.file_size < 0:
                raise ValueError(f'Invalid zip entry size: {info.filename!r}')
            target = (dest / rel).resolve()
            if dest not in target.parents:
                raise ValueError(f'Zip entry resolves outside target directory: {info.filename!r}')
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, 'r') as src, target.open('wb') as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    total_size += len(chunk)
                    if total_size > max_uncompressed_bytes:
                        raise ValueError(
                            f'Uncompressed bundle exceeds limit of {max_uncompressed_bytes} bytes'
                        )
                    dst.write(chunk)
            extracted.append(rel)
    return sorted(extracted)


def _zip_directory(source_dir: Path) -> bytes:
    buf = io.BytesIO()
    root = source_dir.resolve()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for path in sorted(root.rglob('*')):
            if path.is_file():
                archive.write(path, arcname=path.relative_to(root).as_posix())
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
    mapping = {
        '{{INPUT_DIR}}': str(input_dir.resolve()),
        '{{OUTPUT_DIR}}': str(output_dir.resolve()),
        '{{JOB_DIR}}': str(job_dir.resolve()),
    }
    return _substitute_placeholders(raw_inputs, mapping)


def _kill_process_tree(proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == 'win32':
        subprocess.run(
            ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
            capture_output=True,
            check=False,
        )
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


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
    output_files: list[dict[str, Any]] = field(default_factory=list)
    output_json: Any = None
    log_tail: str = ''
    cancel_requested: bool = False
    process: subprocess.Popen[str] | None = None

    def public_view(self) -> dict[str, Any]:
        outputs_dir = self.job_dir / 'outputs'
        has_zip = bool(self.artifact_zip and self.artifact_zip.is_file())
        return {
            'protocol': PROTOCOL_VERSION,
            'job_id': self.job_id,
            'template': self.template,
            'template_sha256': self.template_sha256,
            'save_notebook': self.save_notebook,
            'state': self.state,
            'created_utc': self.created_utc,
            'started_utc': self.started_utc,
            'finished_utc': self.finished_utc,
            'exit_code': self.exit_code,
            'error': self.error,
            'artifact_ready': has_zip or (self.state in ('completed', 'failed', 'cancelled') and outputs_dir.is_dir()),
            'artifact_bytes': self.artifact_zip.stat().st_size if has_zip and self.artifact_zip else 0,
            'output_files': list(self.output_files),
            'output_json': self.output_json,
            'log_tail': self.log_tail,
        }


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
        if not token or len(token) < 8:
            raise ValueError('A shared bearer token of at least 8 characters is required')
        self.ntopcl_exe = ntopcl_exe
        self.templates_dir = templates_dir.resolve()
        self.work_dir = work_dir.resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.timeout_s = max(10, int(timeout_s))
        self.max_upload_bytes = max(1 << 20, int(max_upload_bytes))
        self.keep_jobs = max(1, int(keep_jobs))
        self.extra_ntop_args = list(extra_ntop_args or [])
        self._lock = threading.Lock()
        self._ntop_lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._order: list[str] = []
        self._cached_version: str | None = None
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._worker = threading.Thread(target=self._run_loop, name='ntop-bridge-worker', daemon=True)
        self._worker.start()

    def close(self) -> None:
        self._queue.put(None)
        self._worker.join(timeout=5)

    def check_token(self, auth_header: str | None) -> bool:
        if not auth_header or not auth_header.startswith('Bearer '):
            return False
        provided = auth_header[7:].strip()
        return hmac.compare_digest(provided, self.token)

    def ntopcl_version(self) -> str:
        if self._cached_version is not None:
            return self._cached_version
        try:
            proc = subprocess.run(
                [self.ntopcl_exe, *self.extra_ntop_args, '--version'],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=10,
                check=False,
            )
            out = (proc.stdout or proc.stderr or '').strip()
            version = out.splitlines()[-1] if out else f'exit {proc.returncode}'
        except OSError as exc:
            version = f'unavailable: {exc}'
        except subprocess.TimeoutExpired:
            version = 'timeout'
        self._cached_version = version
        return version

    def health(self) -> dict[str, Any]:
        with self._lock:
            states = {'queued': 0, 'running': 0, 'completed': 0, 'failed': 0, 'cancelled': 0}
            for rec in self._jobs.values():
                if rec.state in states:
                    states[rec.state] += 1
        return {
            'protocol': PROTOCOL_VERSION,
            'status': 'ok',
            'time_utc': _utc_now(),
            'ntopcl_version': self.ntopcl_version(),
            'templates_count': len(_list_templates(self.templates_dir)),
            'jobs': states,
        }

    def inspect_template_schema(self, template_name: str) -> dict[str, Any]:
        tpl_path = _resolve_template(self.templates_dir, template_name)
        with self._ntop_lock, tempfile.TemporaryDirectory(prefix='ntop-schema-', dir=self.work_dir) as tmp:
            tmp_dir = Path(tmp)
            snapshot = tmp_dir / tpl_path.name
            shutil.copy2(tpl_path, snapshot)
            tpl_sha = _sha256_file(snapshot)
            cmd = [self.ntopcl_exe, *self.extra_ntop_args, '-v', '2', '-t', str(snapshot)]
            proc = subprocess.run(
                cmd,
                cwd=tmp_dir,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=min(120, self.timeout_s),
                check=False,
            )
            in_path = tmp_dir / 'input_template.json'
            out_path = tmp_dir / 'output_template.json'
            return {
                'protocol': PROTOCOL_VERSION,
                'template': template_name,
                'template_sha256': tpl_sha,
                'exit_code': proc.returncode,
                'input_template': json.loads(in_path.read_text(encoding='utf-8')) if in_path.is_file() else None,
                'output_template': json.loads(out_path.read_text(encoding='utf-8')) if out_path.is_file() else None,
                'log': ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()[-8000:],
            }

    def submit_job(
        self,
        *,
        template_name: str,
        inputs_payload: dict[str, Any],
        bundle_zip_bytes: bytes | None,
        save_notebook: bool = False,
        build_artifact: bool = True,
        expected_template_sha256: str = '',
    ) -> JobRecord:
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
            shutil.copy2(tpl_path, snapshot_path)
            tpl_sha = _sha256_file(snapshot_path)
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
        )
        with self._lock:
            self._jobs[job_id] = record
            self._order.append(job_id)
            self._prune_old_jobs_locked()
        self._queue.put(job_id)
        return record

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def cancel_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return None
            if rec.state in ('completed', 'failed', 'cancelled'):
                return rec
            rec.cancel_requested = True
            proc = rec.process
            if rec.state == 'queued':
                rec.state = 'cancelled'
                rec.finished_utc = _utc_now()
                rec.error = 'Cancelled before execution'
        if proc is not None:
            _kill_process_tree(proc)
        return rec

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
            self._execute_job(job_id)

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None or rec.cancel_requested or rec.state != 'queued':
                return
            rec.state = 'running'
            rec.started_utc = _utc_now()

        job_dir = rec.job_dir
        output_dir = job_dir / 'outputs'
        input_json_path = job_dir / 'input.json'
        output_json_path = output_dir / 'output.json'
        log_path = output_dir / 'ntopcl.log'

        try:
            snapshot_path = job_dir / 'template_snapshot.ntop'
            if not snapshot_path.is_file():
                raise FileNotFoundError('Job template snapshot is missing')
            actual_sha = _sha256_file(snapshot_path)
            if not hmac.compare_digest(actual_sha, rec.template_sha256):
                raise RuntimeError(
                    f'Template snapshot digest changed before execution ({actual_sha} != {rec.template_sha256})'
                )
            run_notebook = snapshot_path
            if rec.save_notebook:
                run_notebook = output_dir / rec.template
                shutil.copy2(snapshot_path, run_notebook)

            cmd = [
                self.ntopcl_exe,
                *self.extra_ntop_args,
                '-v',
                '2',
                '-j',
                str(input_json_path),
                '-o',
                str(output_json_path),
            ]
            if rec.save_notebook:
                cmd.append('-s')
            cmd.append(str(run_notebook))

            with self._ntop_lock, log_path.open('w', encoding='utf-8', errors='replace') as log_stream:
                proc = subprocess.Popen(
                    cmd,
                    cwd=job_dir,
                    stdout=log_stream,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                )
                with self._lock:
                    rec.process = proc
                    if rec.cancel_requested:
                        _kill_process_tree(proc)

                timed_out = False
                try:
                    exit_code = proc.wait(timeout=self.timeout_s)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _kill_process_tree(proc)
                    exit_code = -1

            log_text = log_path.read_text(encoding='utf-8', errors='replace') if log_path.is_file() else ''
            parsed_out: Any = None
            if output_json_path.is_file():
                try:
                    parsed_out = json.loads(output_json_path.read_text(encoding='utf-8'))
                except ValueError:
                    parsed_out = None

            out_files = [
                {
                    'name': p.relative_to(output_dir).as_posix(),
                    'bytes': p.stat().st_size,
                    'sha256': _sha256_file(p),
                }
                for p in sorted(output_dir.rglob('*'))
                if p.is_file()
            ]
            artifact_path: Path | None = None
            if rec.build_artifact:
                artifact_path = job_dir / 'artifact.zip'
                artifact_path.write_bytes(_zip_directory(output_dir))

            with self._lock:
                rec.process = None
                rec.exit_code = exit_code
                rec.output_files = out_files
                rec.output_json = parsed_out
                rec.log_tail = log_text[-8000:]
                rec.artifact_zip = artifact_path
                rec.finished_utc = _utc_now()
                if rec.cancel_requested:
                    rec.state = 'cancelled'
                    rec.error = 'Cancelled during execution'
                elif timed_out:
                    rec.state = 'failed'
                    rec.error = f'nTopCL exceeded timeout ({self.timeout_s}s)'
                elif exit_code == 0:
                    rec.state = 'completed'
                else:
                    rec.state = 'failed'
                    rec.error = f'nTopCL exited with code {exit_code}'
                self._prune_old_jobs_locked()
        except Exception as exc:
            with self._lock:
                rec.process = None
                rec.state = 'failed'
                rec.error = str(exc)
                rec.finished_utc = _utc_now()
                self._prune_old_jobs_locked()


class _BridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], runtime: BridgeRuntime) -> None:
        self.runtime = runtime
        super().__init__(server_address, _BridgeHandler)


class _BridgeHandler(BaseHTTPRequestHandler):
    server: _BridgeHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f'[{_utc_now()}] {self.address_string()} - {format % args}\n')

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _require_auth(self) -> bool:
        if not self.server.runtime.check_token(self.headers.get('Authorization')):
            self._send_json(HTTPStatus.UNAUTHORIZED, {'error': 'Unauthorized'})
            return False
        return True

    def _read_body(self) -> bytes | None:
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
        return self.rfile.read(length) if length else b''

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        segments = [unquote(seg) for seg in parts.path.strip('/').split('/') if seg]

        if segments == ['health']:
            self._send_json(HTTPStatus.OK, self.server.runtime.health())
            return

        if not self._require_auth():
            return

        if segments == ['v1', 'templates']:
            self._send_json(
                HTTPStatus.OK,
                {
                    'protocol': PROTOCOL_VERSION,
                    'templates': _list_templates(self.server.runtime.templates_dir),
                },
            )
            return

        if len(segments) == 4 and segments[:2] == ['v1', 'templates'] and segments[3] == 'schema':
            try:
                schema = self.server.runtime.inspect_template_schema(segments[2])
            except (ValueError, FileNotFoundError) as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': str(exc)})
                return
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {'error': str(exc)})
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
            if rec is None or rec.state in ('queued', 'running'):
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Job outputs not available'})
                return
            filename = segments[4]
            if not filename or '/' in filename or '\\' in filename or filename in ('.', '..'):
                self._send_json(HTTPStatus.BAD_REQUEST, {'error': 'Invalid output filename'})
                return
            outputs_root = (rec.job_dir / 'outputs').resolve()
            candidate = (outputs_root / filename).resolve()
            if candidate.parent != outputs_root or not candidate.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {'error': f'Output file not found: {filename}'})
                return
            size = candidate.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(size))
            self.send_header('Content-Disposition', f'attachment; filename="{candidate.name}"')
            self.end_headers()
            with candidate.open('rb') as stream:
                while chunk := stream.read(1 << 20):
                    self.wfile.write(chunk)
            return

        if len(segments) == 4 and segments[:2] == ['v1', 'jobs'] and segments[3] == 'artifact':
            rec = self.server.runtime.get_job(segments[2])
            if rec is None or rec.state in ('queued', 'running'):
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Artifact not available'})
                return
            if rec.artifact_zip is not None and rec.artifact_zip.is_file():
                data = rec.artifact_zip.read_bytes()
            else:
                outputs_dir = rec.job_dir / 'outputs'
                if not outputs_dir.is_dir():
                    self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Artifact not available'})
                    return
                data = _zip_directory(outputs_dir)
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
                    inputs_payload = json.loads(unquote(raw_inputs_header)) if raw_inputs_header else None
                    if inputs_payload is None:
                        with zipfile.ZipFile(io.BytesIO(body), 'r') as zf:
                            if '_bridge_inputs.json' in zf.namelist():
                                inputs_payload = json.loads(zf.read('_bridge_inputs.json').decode('utf-8'))
                            else:
                                inputs_payload = {'inputs': []}
                    bundle_bytes: bytes | None = body
                else:
                    req = json.loads(body.decode('utf-8'))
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
                )
            except (ValueError, KeyError, zipfile.BadZipFile) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {'error': str(exc)})
                return
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {'error': str(exc)})
                return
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


def _http_request(
    url: str,
    *,
    method: str = 'GET',
    token: str = '',
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout_s: int = 60,
) -> tuple[int, bytes]:
    req_headers = dict(headers or {})
    if token:
        req_headers['Authorization'] = f'Bearer {token}'
    req = Request(url, data=data, headers=req_headers, method=method)
    opener = build_opener(ProxyHandler({})) if _should_bypass_proxy(url) else None
    try:
        ctx = opener.open(req, timeout=timeout_s) if opener is not None else urlopen(req, timeout=timeout_s)
        with ctx as resp:
            return resp.status, resp.read()
    except HTTPError as err:
        return err.code, err.read()
    except URLError as err:
        raise RuntimeError(f'Cannot reach nTop bridge at {url}: {err.reason}') from err


def _pack_bundle_with_inputs(
    bundle_dir: Path | None,
    inputs_payload: dict[str, Any],
    *,
    upload_manifest: list[dict[str, Any]] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        if upload_manifest is not None:
            if bundle_dir is None:
                raise ValueError('upload_manifest requires bundle_dir')
            root = bundle_dir.resolve()
            if not root.is_dir():
                raise FileNotFoundError(f'Upload directory not found: {root}')
            actual_files = sorted(
                p.relative_to(root).as_posix()
                for p in root.rglob('*')
                if p.is_file() or p.is_symlink()
            )
            expected_names = sorted(str(rec['name']) for rec in upload_manifest)
            if actual_files != expected_names:
                raise ValueError(
                    f'Upload directory contents {actual_files!r} do not match prepared manifest {expected_names!r}'
                )
            for rec in sorted(upload_manifest, key=lambda r: str(r['name'])):
                rel_name = str(rec['name'])
                member = root / rel_name
                if member.is_symlink() or not member.is_file():
                    raise ValueError(f'Upload member {rel_name!r} must be a regular file')
                raw_bytes = member.read_bytes()
                if len(raw_bytes) != int(rec['bytes']):
                    raise ValueError(f'Upload member {rel_name!r} size changed since prepare')
                actual_sha = hashlib.sha256(raw_bytes).hexdigest()
                if not hmac.compare_digest(actual_sha, str(rec['sha256']).lower()):
                    raise ValueError(f'Upload member {rel_name!r} sha256 changed since prepare')
                archive.writestr(rel_name, raw_bytes)
        elif bundle_dir is not None:
            root = bundle_dir.resolve()
            if not root.is_dir():
                raise FileNotFoundError(f'Bundle directory not found: {root}')
            for path in sorted(root.rglob('*')):
                if path.is_file():
                    archive.write(path, arcname=path.relative_to(root).as_posix())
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


def fetch_remote_output_file(
    server_url: str,
    *,
    token: str,
    job_id: str,
    filename: str,
    dest_path: Path,
    timeout_s: int = 120,
) -> Path:
    """Download one named file from a completed remote job without zipping large artifacts."""
    if not filename or '/' in filename or '\\' in filename or filename in ('.', '..'):
        raise ValueError(f'Invalid remote output filename: {filename!r}')
    base = server_url.rstrip('/')
    st, data = _http_request(
        f'{base}/v1/jobs/{quote(job_id, safe="")}/files/{quote(filename, safe="")}',
        token=token,
        timeout_s=timeout_s,
    )
    if st != HTTPStatus.OK:
        raise RuntimeError(f'Remote file download failed for {filename!r} (HTTP {st})')
    dest = dest_path.resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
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
) -> dict[str, Any]:
    """Upload an export bundle, wait for remote nTopCL execution, and verify outputs."""
    if expected_template_sha256 and not _is_sha256_hex(expected_template_sha256.lower()):
        raise ValueError(f'Invalid expected_template_sha256: {expected_template_sha256!r}')

    base = server_url.rstrip('/')
    # Single-read verify-and-pack prevents TOCTOU tampering between verification and ZIP creation.
    payload = _pack_bundle_with_inputs(bundle_dir, inputs_payload, upload_manifest=upload_manifest)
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
        token=token,
        headers=headers,
        data=payload,
        timeout_s=max(120, timeout_s),
    )
    if status not in (HTTPStatus.OK, HTTPStatus.ACCEPTED):
        raise RuntimeError(f'Submit failed (HTTP {status}): {raw.decode("utf-8", errors="replace")}')
    job = json.loads(raw.decode('utf-8'))
    job_id = str(job.get('job_id') or '')
    if not job_id:
        raise RuntimeError('Submit response missing job_id')

    deadline = time.monotonic() + timeout_s
    while job['state'] in ('queued', 'running'):
        if time.monotonic() > deadline:
            raise TimeoutError(f'Timed out waiting for remote nTop job {job_id}')
        time.sleep(poll_interval_s)
        st, body = _http_request(f'{base}/v1/jobs/{job_id}', token=token, timeout_s=30)
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Poll failed (HTTP {st}): {body.decode("utf-8", errors="replace")}')
        job = json.loads(body.decode('utf-8'))
        if str(job.get('job_id') or '') != job_id:
            raise RuntimeError(
                f'Poll response job_id mismatch: got {job.get("job_id")!r}, expected {job_id!r}'
            )

    if job.get('state') == 'completed':
        if str(job.get('job_id') or '') != job_id:
            raise RuntimeError(f'Completed response job_id mismatch: {job.get("job_id")!r} != {job_id!r}')
        if job.get('template') != template:
            raise RuntimeError(f'Remote job returned template {job.get("template")!r}, expected {template!r}')
        if expected_template_sha256:
            got_sha = str(job.get('template_sha256') or '').lower()
            if not _is_sha256_hex(got_sha) or not hmac.compare_digest(got_sha, expected_template_sha256.lower()):
                raise RuntimeError(
                    f'Remote job executed template sha256 {got_sha!r}, expected {expected_template_sha256.lower()!r}'
                )
        if require_output_json:
            outputs = _extract_output_entries(job.get('output_json'))
            for idx, item in enumerate(outputs):
                if not isinstance(item, dict) or not item or 'value' not in item:
                    raise RuntimeError(f'Remote job output.json outputs[{idx}] is empty or missing value')
                _validate_output_json_value(item.get('value'), f'outputs[{idx}]', allow_zero_scalar=False)
            vols = _extract_ntop_volumes_mm3(outputs)
            if vols is not None:
                if any(v <= 0.0 for v in vols):
                    raise RuntimeError(f'Remote job Volumes_mm3 contains non-positive value: {vols!r}')
                job['volumes_mm3'] = vols
                if len(vols) == 5:
                    closure = abs((vols[1] + vols[2] + vols[3]) - vols[4]) / max(vols[4], 1e-12)
                    job['volume_closure_rel_err'] = closure
                elif len(vols) == 3:
                    job['volume_sum_mm3'] = vols[0] + vols[1] + vols[2]
        if required_outputs:
            by_name = {str(item.get('name')): item for item in (job.get('output_files') or []) if isinstance(item, dict)}
            for req_name in required_outputs:
                rec = by_name.get(req_name)
                if rec is None or int(rec.get('bytes', 0)) <= 0 or not _is_sha256_hex(str(rec.get('sha256', '')).lower()):
                    raise RuntimeError(f'Remote job missing non-empty required output {req_name!r}')

    if output_dir is not None and job.get('artifact_ready'):
        st, zip_bytes = _http_request(f'{base}/v1/jobs/{job_id}/artifact', token=token, timeout_s=max(120, timeout_s))
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Artifact download failed (HTTP {st})')
        extracted = _extract_zip_safely(zip_bytes, output_dir, max_uncompressed_bytes=DEFAULT_MAX_UPLOAD_BYTES * 2)
        job['downloaded_files'] = extracted
        job['downloaded_dir'] = str(output_dir.resolve())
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
) -> dict[str, Any]:
    """Verify a sealed 14- or 15-file Route 2 nTop package on disk without mutating it."""
    root = bundle_dir.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f'Bundle directory not found: {root}')

    mapping_path = root / 'ntop_mapping.json'
    prov_path = root / 'provenance.json'
    if not mapping_path.is_file() or not prov_path.is_file():
        raise ValueError(f'{root}: missing ntop_mapping.json or provenance.json')

    actual_prov_sha = _sha256_file(prov_path)
    if expected_provenance_sha256:
        if not _is_sha256_hex(expected_provenance_sha256.lower()):
            raise ValueError(f'Invalid expected_provenance_sha256: {expected_provenance_sha256!r}')
        if not hmac.compare_digest(actual_prov_sha, expected_provenance_sha256.lower()):
            raise ValueError(
                f'provenance.json sha256 {actual_prov_sha} does not match expected {expected_provenance_sha256}'
            )

    mapping = json.loads(mapping_path.read_text(encoding='utf-8'))
    provenance = json.loads(prov_path.read_text(encoding='utf-8'))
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

    actual_entries = sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() or p.is_symlink())
    if sorted(ordered_names) != actual_entries:
        raise ValueError(f'Bundle files {actual_entries!r} do not match sealed ordered_names {sorted(ordered_names)!r}')
    for rel_name in ordered_names:
        member = root / rel_name
        if member.is_symlink() or not member.is_file():
            raise ValueError(f'{rel_name}: must be a regular file')

    mapping_files = mapping.get('files')
    if not isinstance(mapping_files, list) or [f.get('name') for f in mapping_files] != list(ordered_names[:-2]):
        raise ValueError('ntop_mapping.json files list does not match ordered_names')
    for rec in mapping_files:
        member = root / rec['name']
        if member.stat().st_size != int(rec['bytes']):
            raise ValueError(f'{rec["name"]}: size mismatch ({member.stat().st_size} != {rec["bytes"]})')
        actual_sha = _sha256_file(member)
        if not _is_sha256_hex(rec.get('sha256')) or not hmac.compare_digest(actual_sha, rec['sha256']):
            raise ValueError(f'{rec["name"]}: sha256 mismatch ({actual_sha} != {rec.get("sha256")!r})')

    mapping_rec = {
        'name': 'ntop_mapping.json',
        'bytes': mapping_path.stat().st_size,
        'sha256': _sha256_file(mapping_path),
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
        root, counts=raw_counts, domain_mm=domain_mm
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
        _validate_point_map_csv(root / 'tpms_implicit.csv', expected_cols=4, counts=imp_counts, domain_mm=domain_mm)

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
    if not (math.isfinite(t_shell_mm) and t_shell_mm > 0):
        raise ValueError(f't_shell_mm must be positive finite, got {t_shell_mm!r}')
    if not (math.isfinite(eta_mm) and 0.0 < eta_mm < 0.5 * t_shell_mm):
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
        if list(port['flow']) != expected_flow:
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
) -> dict[str, Any]:
    """Verify a sealed Route 2 bundle, bind it to the workstation schema, and stage inputs in run_dir."""
    if stage not in ('implicit', 'phase', 'shell', 'phase_ntop', 'shell_ntop'):
        raise ValueError(f'stage must be implicit, phase, shell, phase_ntop, or shell_ntop, got {stage!r}')
    is_ntop_only = stage.endswith('_ntop')
    if not is_ntop_only and not (math.isfinite(mesh_tol_mm) and mesh_tol_mm > 0):
        raise ValueError(f'mesh_tol_mm must be positive finite, got {mesh_tol_mm!r}')

    verified = verify_sealed_v2_bundle(bundle_dir, expected_provenance_sha256=expected_provenance_sha256)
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

    if schema_file is not None:
        schema_doc = json.loads(schema_file.read_text(encoding='utf-8'))
    elif server_url:
        st, body = _http_request(
            f'{server_url.rstrip("/")}/v1/templates/{quote(resolved_template, safe="")}/schema',
            token=token,
            timeout_s=120,
        )
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Schema query failed (HTTP {st}): {body.decode("utf-8", errors="replace")}')
        schema_doc = json.loads(body.decode('utf-8'))
    else:
        raise ValueError('Supply either --server or --schema-file to prepare inputs')

    if schema_doc.get('exit_code') != 0:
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
        if not name or name in seen_names:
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
        shutil.copy2(verified['bundle_dir'] / rel_name, upload_dir / rel_name)

    probes = _build_probe_points_mm(mapping)
    probe_bytes = ''.join(f'{p[0]:.17g},{p[1]:.17g},{p[2]:.17g}\n' for p in probes).encode('ascii')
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

    inputs_doc = {
        'description': str(in_tpl.get('description', '')),
        'title': str(in_tpl.get('title', resolved_template)),
        'inputs': filled_inputs,
    }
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
        'probe_count': len(probes),
        'required_outputs': required_outputs,
        'inputs_json': str(inputs_path),
        'inputs_sha256': hashlib.sha256(inputs_bytes).hexdigest(),
        'upload_dir': str(upload_dir),
        'upload_manifest': upload_manifest,
    }
    receipt_path = run_root / 'build_receipt.json'
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return receipt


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
    p_health.add_argument('--server', required=True, help='Bridge base URL, e.g. http://100.91.218.124:8765')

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

    args = parser.parse_args(argv)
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
            f'TM1 nTop bridge ({PROTOCOL_VERSION}) listening on http://{args.host}:{args.port}\n'
            f'  templates: {runtime.templates_dir}\n'
            f'  work_dir : {runtime.work_dir}\n'
            f'  ntopcl   : {args.ntopcl} ({runtime.ntopcl_version()})',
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

    if args.cmd == 'health':
        status, body = _http_request(f'{args.server.rstrip("/")}/health', timeout_s=15)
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
            token=prep_token,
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
        status, body = _http_request(f'{base}/v1/templates', token=token, timeout_s=15)
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    if args.cmd == 'schema':
        status, body = _http_request(
            f'{base}/v1/templates/{quote(args.template, safe="")}/schema',
            token=token,
            timeout_s=120,
        )
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    if args.cmd == 'fetch-file':
        saved = fetch_remote_output_file(
            base, token=token, job_id=args.job_id, filename=args.file, dest_path=args.out, timeout_s=args.timeout_s
        )
        print(json.dumps({'saved': str(saved), 'bytes': saved.stat().st_size, 'sha256': _sha256_file(saved)}, indent=2))
        return 0

    if args.cmd == 'cancel':
        status, body = _http_request(
            f'{base}/v1/jobs/{quote(args.job_id, safe="")}/cancel',
            method='POST',
            token=token,
            timeout_s=30,
        )
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    save_notebook_flag = bool(args.save_notebook)
    if args.receipt is not None:
        rec_doc = json.loads(args.receipt.read_text(encoding='utf-8'))
        if not isinstance(rec_doc, dict) or rec_doc.get('protocol') != PROTOCOL_VERSION:
            raise SystemExit(f'Invalid or unsupported receipt protocol in {args.receipt}')
        stage_name = str(rec_doc.get('stage') or '')
        if stage_name not in ('implicit', 'phase', 'shell', 'phase_ntop', 'shell_ntop'):
            raise SystemExit(f'Invalid stage in receipt {args.receipt}: {stage_name!r}')
        is_ntop_stage = stage_name.endswith('_ntop')
        save_notebook_flag = bool(save_notebook_flag or rec_doc.get('save_notebook') or is_ntop_stage)
        template_name = str(rec_doc.get('template') or '')
        expected_tpl_sha = str(rec_doc.get('template_sha256') or '').lower()
        if not template_name or not _is_sha256_hex(expected_tpl_sha):
            raise SystemExit(f'Receipt {args.receipt} missing valid template or template_sha256')
        inputs_sha = str(rec_doc.get('inputs_sha256') or '').lower()
        if not _is_sha256_hex(inputs_sha) or not rec_doc.get('inputs_json'):
            raise SystemExit(f'Receipt {args.receipt} missing valid inputs_json or inputs_sha256')
        inputs_path = Path(rec_doc['inputs_json'])
        # Single-read verify-and-parse eliminates TOCTOU on inputs.json.
        raw_inputs_bytes = inputs_path.read_bytes()
        if not hmac.compare_digest(hashlib.sha256(raw_inputs_bytes).hexdigest(), inputs_sha):
            raise SystemExit(f'Prepared inputs.json digest mismatch for receipt {args.receipt}')
        inputs_payload = json.loads(raw_inputs_bytes.decode('utf-8'))
        upload_manifest = rec_doc.get('upload_manifest')
        if not isinstance(upload_manifest, list) or not upload_manifest or not rec_doc.get('upload_dir'):
            raise SystemExit(f'Receipt {args.receipt} missing valid upload_dir or upload_manifest')
        bundle_dir = Path(rec_doc['upload_dir'])
        stage_required = _required_outputs_for_stage(stage_name, template_name)
        declared_required = rec_doc.get('required_outputs')
        if not isinstance(declared_required, list) or not set(stage_required).issubset(set(declared_required)):
            raise SystemExit(
                f'Receipt {args.receipt} required_outputs {declared_required!r} missing stage minimum {stage_required!r}'
            )
        # Cross-verify receipt semantic consistency against the staged provenance & mapping snapshot.
        rec_prov_sha = str(rec_doc.get('provenance_sha256') or '').lower()
        rec_map_sha = str(rec_doc.get('mapping_sha256') or '').lower()
        if not _is_sha256_hex(rec_prov_sha) or not _is_sha256_hex(rec_map_sha):
            raise SystemExit(f'Receipt {args.receipt} missing valid provenance_sha256 or mapping_sha256')
        manifest_by_name = {
            str(item.get('name')): item for item in upload_manifest if isinstance(item, dict)
        }
        prov_rec = manifest_by_name.get('provenance.json')
        map_rec = manifest_by_name.get('ntop_mapping.json')
        if prov_rec is None or not hmac.compare_digest(str(prov_rec.get('sha256', '')).lower(), rec_prov_sha):
            raise SystemExit(f'Receipt {args.receipt} upload_manifest provenance.json disagrees with provenance_sha256')
        if map_rec is None or not hmac.compare_digest(str(map_rec.get('sha256', '')).lower(), rec_map_sha):
            raise SystemExit(f'Receipt {args.receipt} upload_manifest ntop_mapping.json disagrees with mapping_sha256')
        staged_map_bytes = (bundle_dir / 'ntop_mapping.json').read_bytes()
        if (
            len(staged_map_bytes) != int(map_rec.get('bytes', -1))
            or not hmac.compare_digest(hashlib.sha256(staged_map_bytes).hexdigest(), rec_map_sha)
        ):
            raise SystemExit(f'Staged ntop_mapping.json changed since prepare for receipt {args.receipt}')
        staged_map = json.loads(staged_map_bytes.decode('utf-8'))
        staged_topo = str((staged_map.get('tpms') or {}).get('topology') or '')
        if rec_doc.get('topology') != staged_topo:
            raise SystemExit(f'Receipt {args.receipt} topology {rec_doc.get("topology")!r} disagrees with staged {staged_topo!r}')
        in_list = inputs_payload.get('inputs')
        if not isinstance(in_list, list):
            raise SystemExit(f'Receipt {args.receipt} inputs.json missing inputs list')
        in_by_name: dict[str, dict[str, Any]] = {}
        for item in in_list:
            if not isinstance(item, dict) or not item.get('name'):
                raise SystemExit(f'Receipt {args.receipt} inputs.json contains invalid entry')
            nm = str(item['name'])
            if nm in in_by_name:
                raise SystemExit(f'Receipt {args.receipt} inputs.json contains duplicate input {nm!r}')
            in_by_name[nm] = item
        if set(in_by_name) != _EXACT_INPUTS_BY_STAGE[stage_name]:
            raise SystemExit(f'Receipt {args.receipt} inputs.json input set does not match stage {stage_name!r}')
        # Verify canonical file-path bindings and strictly positive mesh_tol_mm (when STL stage).
        if stage_name == 'implicit':
            expected_file_vals = {
                'implicit_csv': '{{INPUT_DIR}}/tpms_implicit.csv',
                'output_stl': '{{OUTPUT_DIR}}/CoreBody.stl',
            }
        else:
            expected_file_vals = {
                'phase_x_csv': '{{INPUT_DIR}}/phase_x.csv',
                'phase_y_csv': '{{INPUT_DIR}}/phase_y.csv',
                'phase_z_csv': '{{INPUT_DIR}}/phase_z.csv',
                'grad_phase_x_csv': '{{INPUT_DIR}}/grad_phase_x.csv',
                'grad_phase_y_csv': '{{INPUT_DIR}}/grad_phase_y.csv',
                'grad_phase_z_csv': '{{INPUT_DIR}}/grad_phase_z.csv',
                'tfield_csv': '{{INPUT_DIR}}/tfield.csv',
                'probe_in_csv': '{{INPUT_DIR}}/job_probes.csv',
                'probe_out_csv': '{{OUTPUT_DIR}}/probe_values.csv',
            }
            if not is_ntop_stage:
                expected_file_vals['output_stl'] = '{{OUTPUT_DIR}}/FinalBody.stl' if stage_name == 'shell' else '{{OUTPUT_DIR}}/CoreBody.stl'
        for fk, fexp in expected_file_vals.items():
            if in_by_name[fk].get('value') != fexp:
                raise SystemExit(
                    f'Receipt {args.receipt} inputs.json file binding {fk}={in_by_name[fk].get("value")!r} != {fexp!r}'
                )
        mesh_tol_val: float | None = None
        if not is_ntop_stage:
            mesh_tol_entry = in_by_name['mesh_tol_mm']
            mt_val_raw = _parse_finite_float(mesh_tol_entry.get('value'), 'inputs.mesh_tol_mm')
            mt_scale = _convert_length_mm(1.0, mesh_tol_entry.get('units'), 'mesh_tol_mm')
            mesh_tol_val = mt_val_raw / mt_scale
            if mesh_tol_val <= 0.0:
                raise SystemExit(f'Receipt {args.receipt} inputs.json mesh_tol_mm must be > 0, got {mesh_tol_val}')
        dom_mm = [_parse_finite_float(v, f'domain_mm[{i}]') for i, v in enumerate(staged_map['domain_mm'])]
        for axis_i, key_name in enumerate(('Lx_mm', 'Ly_mm', 'Lz_mm')):
            entry = in_by_name[key_name]
            got_val = _parse_finite_float(entry.get('value'), f'inputs.{key_name}')
            exp_val = _convert_length_mm(dom_mm[axis_i], entry.get('units'), key_name)
            if abs(got_val - exp_val) > 1e-6 * max(1.0, abs(exp_val)):
                raise SystemExit(f'Receipt {args.receipt} inputs.json {key_name} disagrees with staged ntop_mapping.json')
        if stage_name in ('phase', 'shell', 'phase_ntop', 'shell_ntop'):
            staged_wall = staged_map.get('wall') or {}
            staged_tpms = staged_map.get('tpms') or {}
            for key_name, expected_raw in (
                ('delta_levelset', staged_tpms.get('delta_levelset')),
                ('epsG', staged_wall.get('epsG')),
                ('Gmax', staged_wall.get('Gmax')),
            ):
                got_v = _parse_finite_float(in_by_name[key_name].get('value'), f'inputs.{key_name}')
                exp_v = _parse_finite_float(expected_raw, key_name)
                if abs(got_v - exp_v) > 1e-9 * max(1.0, abs(exp_v)):
                    raise SystemExit(
                        f'Receipt {args.receipt} inputs.json {key_name} ({got_v}) disagrees with staged {exp_v}'
                    )
            r_entry = in_by_name['R_mm']
            got_r = _parse_finite_float(r_entry.get('value'), 'inputs.R_mm')
            exp_r = _convert_length_mm(_parse_finite_float(staged_wall.get('R_mm'), 'wall.R_mm'), r_entry.get('units'), 'R_mm')
            if abs(got_r - exp_r) > 1e-6 * max(1.0, abs(exp_r)):
                raise SystemExit(f'Receipt {args.receipt} inputs.json R_mm disagrees with staged ntop_mapping.json')
        if stage_name in ('shell', 'shell_ntop'):
            ts_entry = in_by_name['t_shell_mm']
            ts_val_raw = _parse_finite_float(ts_entry.get('value'), 'inputs.t_shell_mm')
            ts_scale = _convert_length_mm(1.0, ts_entry.get('units'), 't_shell_mm')
            t_shell_mm_val = ts_val_raw / ts_scale
            if t_shell_mm_val <= 0.0:
                raise SystemExit(f'Receipt {args.receipt} shell inputs.json t_shell_mm must be > 0')
            eta_val = _compute_shell_eta_mm(stage_name, mesh_tol_val)
            if eta_val >= 0.5 * t_shell_mm_val:
                raise SystemExit(f'Receipt {args.receipt} shell inputs.json eta_mm >= t_shell_mm/2')
            exp_boxes = compute_port_boxes_mm(
                staged_map['ports'], dom_mm, t_shell_mm=t_shell_mm_val, eta_mm=eta_val
            )
            for box_key, exp_pt in exp_boxes.items():
                pt_entry = in_by_name[box_key]
                if not isinstance(pt_entry.get('value'), list) or len(pt_entry['value']) != 3:
                    raise SystemExit(f'Receipt {args.receipt} shell inputs.json invalid {box_key}')
                got_pt = [_parse_finite_float(a, f'inputs.{box_key}[{d}]') for d, a in enumerate(pt_entry['value'])]
                exp_conv = [_convert_length_mm(b, pt_entry.get('units'), f'{box_key}[{d}]') for d, b in enumerate(exp_pt)]
                if any(
                    abs(a - b) > 1e-6 * max(1.0, abs(b))
                    for a, b in zip(got_pt, exp_conv, strict=True)
                ):
                    raise SystemExit(
                        f'Receipt {args.receipt} shell inputs.json port box {box_key} disagrees with staged ntop_mapping.json'
                    )
        required_outputs = list(dict.fromkeys([*stage_required, *(str(x) for x in declared_required)]))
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
        require_output_json=require_output_json,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('state') == 'completed' else 1


if __name__ == '__main__':
    sys.exit(main())
