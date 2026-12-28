"""Standalone HTTP bridge and CLI client for remote headless nTopCL builds.

Uses only the Python standard library so a single file copy runs directly on a
Windows workstation hosting nTop Automate (`ntopcl.exe`) without installing tm1.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import queue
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
    artifact_zip: Path | None = None
    output_json: Any = None
    log_tail: str = ''
    cancel_requested: bool = False
    process: subprocess.Popen[str] | None = None

    def public_view(self) -> dict[str, Any]:
        return {
            'protocol': PROTOCOL_VERSION,
            'job_id': self.job_id,
            'template': self.template,
            'save_notebook': self.save_notebook,
            'state': self.state,
            'created_utc': self.created_utc,
            'started_utc': self.started_utc,
            'finished_utc': self.finished_utc,
            'exit_code': self.exit_code,
            'error': self.error,
            'artifact_ready': bool(self.artifact_zip and self.artifact_zip.is_file()),
            'artifact_bytes': self.artifact_zip.stat().st_size if self.artifact_zip and self.artifact_zip.is_file() else 0,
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
            cmd = [self.ntopcl_exe, *self.extra_ntop_args, '-v', '2', '-t', str(tpl_path)]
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
    ) -> JobRecord:
        _resolve_template(self.templates_dir, template_name)
        job_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
        job_dir = (self.work_dir / f'job-{job_id}').resolve()
        input_dir = job_dir / 'inputs'
        output_dir = job_dir / 'outputs'
        input_dir.mkdir(parents=True, exist_ok=False)
        output_dir.mkdir(parents=True, exist_ok=False)

        try:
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
            save_notebook=bool(save_notebook),
            job_dir=job_dir,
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
            src_template = _resolve_template(self.templates_dir, rec.template)
            run_notebook = src_template
            if rec.save_notebook:
                run_notebook = output_dir / src_template.name
                shutil.copy2(src_template, run_notebook)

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

            artifact_path = job_dir / 'artifact.zip'
            artifact_path.write_bytes(_zip_directory(output_dir))

            with self._lock:
                rec.process = None
                rec.exit_code = exit_code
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

        if len(segments) == 4 and segments[:2] == ['v1', 'jobs'] and segments[3] == 'artifact':
            rec = self.server.runtime.get_job(segments[2])
            if rec is None or rec.artifact_zip is None or not rec.artifact_zip.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Artifact not available'})
                return
            data = rec.artifact_zip.read_bytes()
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
                    bundle_bytes = None

                rec = self.server.runtime.submit_job(
                    template_name=template_name,
                    inputs_payload=inputs_payload,
                    bundle_zip_bytes=bundle_bytes,
                    save_notebook=save_notebook,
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


def _pack_bundle_with_inputs(bundle_dir: Path | None, inputs_payload: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        if bundle_dir is not None:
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
) -> dict[str, Any]:
    """Upload an export bundle, wait for remote nTopCL execution, and download outputs."""
    base = server_url.rstrip('/')
    payload = _pack_bundle_with_inputs(bundle_dir, inputs_payload)
    status, raw = _http_request(
        f'{base}/v1/jobs',
        method='POST',
        token=token,
        headers={
            'Content-Type': 'application/zip',
            'X-TM1-Template': quote(template, safe=''),
            'X-TM1-Save-Notebook': 'true' if save_notebook else 'false',
        },
        data=payload,
        timeout_s=max(120, timeout_s),
    )
    if status not in (HTTPStatus.OK, HTTPStatus.ACCEPTED):
        raise RuntimeError(f'Submit failed (HTTP {status}): {raw.decode("utf-8", errors="replace")}')
    job = json.loads(raw.decode('utf-8'))
    job_id = job['job_id']

    deadline = time.monotonic() + timeout_s
    while job['state'] in ('queued', 'running'):
        if time.monotonic() > deadline:
            raise TimeoutError(f'Timed out waiting for remote nTop job {job_id}')
        time.sleep(poll_interval_s)
        st, body = _http_request(f'{base}/v1/jobs/{job_id}', token=token, timeout_s=30)
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Poll failed (HTTP {st}): {body.decode("utf-8", errors="replace")}')
        job = json.loads(body.decode('utf-8'))

    if output_dir is not None and job.get('artifact_ready'):
        st, zip_bytes = _http_request(f'{base}/v1/jobs/{job_id}/artifact', token=token, timeout_s=max(120, timeout_s))
        if st != HTTPStatus.OK:
            raise RuntimeError(f'Artifact download failed (HTTP {st})')
        extracted = _extract_zip_safely(zip_bytes, output_dir, max_uncompressed_bytes=DEFAULT_MAX_UPLOAD_BYTES * 2)
        job['downloaded_files'] = extracted
        job['downloaded_dir'] = str(output_dir.resolve())
    return job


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

    p_sub = sub.add_parser('submit', help='Submit a bundle to remote bridge and download outputs')
    p_sub.add_argument('--server', required=True)
    p_sub.add_argument('--template', required=True)
    p_sub.add_argument('--inputs', type=Path, required=True, help='JSON file with nTopCL inputs (supports {{INPUT_DIR}} / {{OUTPUT_DIR}})')
    p_sub.add_argument('--bundle-dir', type=Path, default=None, help='Optional CSV/export directory to upload')
    p_sub.add_argument('--out-dir', type=Path, default=None, help='Local directory to extract returned artifacts')
    p_sub.add_argument('--save-notebook', action='store_true', help='Ask nTopCL to save and return the rebuilt .ntop file')
    p_sub.add_argument('--timeout-s', type=int, default=DEFAULT_TIMEOUT_S)
    p_sub.add_argument('--token', default='')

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

    if args.cmd == 'cancel':
        status, body = _http_request(
            f'{base}/v1/jobs/{quote(args.job_id, safe="")}/cancel',
            method='POST',
            token=token,
            timeout_s=30,
        )
        print(body.decode('utf-8', errors='replace'))
        return 0 if status == HTTPStatus.OK else 1

    inputs_payload = json.loads(args.inputs.read_text(encoding='utf-8'))
    result = submit_remote_build(
        base,
        token=token,
        template=args.template,
        inputs_payload=inputs_payload,
        bundle_dir=args.bundle_dir,
        output_dir=args.out_dir,
        save_notebook=args.save_notebook,
        timeout_s=args.timeout_s,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('state') == 'completed' else 1


if __name__ == '__main__':
    sys.exit(main())
