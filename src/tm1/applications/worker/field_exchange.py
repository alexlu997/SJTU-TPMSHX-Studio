from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
from typing import Any

import numpy as np

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.history_store import open_verified_archive_outputs
from tm1.file_io.metrics_io import load_metrics
from tm1.file_io.output_lock import hold_lock
from tm1.file_io.result_io import ResultFieldIndex, open_result_fields

FORMAT = 'tm1.field-block/0'
GROUP_FORMAT = 'tm1.field-block/1'
FIELD_BLOCK_CAP_BYTES = 64 * 1024 * 1024    # 64 MiB single field block
SURFACE_MESH_CAP_BYTES = 128 * 1024 * 1024  # 128 MiB single surface mesh
SESSION_CAP_BYTES = 128 * 1024 * 1024       # 128 MiB shared Worker exchange session cap
MAX_SAFE_INT = (1 << 53) - 1
REQUIRED_FIELDS = ('Ta', 'Tb', 'Ts')
FIELD_GROUPS = ('pressure', 'speed', 'velocity_A', 'velocity_B')
VELOCITY_MAGNITUDE_RTOL = 1e-12
_HEADER_CACHE_MAX = 8
_HEX32_RE = re.compile(r'^[0-9a-f]{32}$')
_ENV_ROOT = 'TM1_FIELD_EXCHANGE_ROOT'


def study_evidence(selection, result_id):
    """Bind the cache to the committed row and selection, independent of the token."""
    from .study_security import digest

    return digest(selection['pick']), selection['config_sha256'], result_id


def write_array(stream, arr: np.ndarray) -> int:
    """Write a little-endian array in C order. Reject short writes."""
    if not arr.nbytes:
        return 0
    arr = np.ascontiguousarray(arr, dtype=arr.dtype.newbyteorder('<'))
    if stream.write(memoryview(arr).cast('B')) != arr.nbytes:
        raise OSError('Incomplete exchange array write.')
    return arr.nbytes


@dataclass
class _BlockEntry:
    paths: list[Path]
    byte_length: int
    job_id: str
    result_id: str
    failed_unlink: bool = False
    releasing: bool = False


class FieldExchange:
    """Session-scoped binary field-block publisher enforcing tm1.field-block/0."""

    def __init__(self, root: str | Path | None = None, *, cap_bytes: int = SESSION_CAP_BYTES):
        raw_root = root if root is not None else os.environ.get(_ENV_ROOT)
        self.cap_bytes = int(cap_bytes)
        self._lock = threading.Lock()
        self._reserved_bytes = 0
        self._closed = False
        self._blocks: dict[str, _BlockEntry] = {}
        self._header_cache: OrderedDict[tuple, ResultFieldIndex] = OrderedDict()
        self._read = threading.local()
        self.session_token: str | None = None
        self.session_dir: Path | None = None
        self._lock_cm = None
        if raw_root:
            base = Path(raw_root).expanduser().resolve()
            base.mkdir(parents=True, exist_ok=True)
            token = secrets.token_hex(16)
            session_dir = base / token
            session_dir.mkdir(mode=0o700, exist_ok=False)
            lock_cm = hold_lock(session_dir / 'session.lock')
            lock_cm.__enter__()
            self.session_token = token
            self.session_dir = session_dir
            self._lock_cm = lock_cm

    @property
    def enabled(self) -> bool:
        return self.session_dir is not None and self.session_token is not None

    @contextmanager
    def study_read(self, request):
        """Roll back only this read if the pinned archive or ticket fails its exit checks."""
        with ExitStack() as rollback:
            self._read.evidence = study_evidence(request, request.get('expected_result_id'))
            self._read.rollback = rollback
            try:
                yield
                rollback.pop_all()
            finally:
                del self._read.rollback, self._read.evidence

    def _reserve(self, nbytes: int, *, block_cap_bytes: int | None = None, oversize_code: str = 'block.too_large') -> Path:
        effective_cap = self.cap_bytes if block_cap_bytes is None else min(self.cap_bytes, int(block_cap_bytes))
        if nbytes <= 0 or nbytes > effective_cap:
            raise ProtocolError(
                -32000, oversize_code,
                f'Exchange block requires {nbytes} bytes, exceeding cap {effective_cap} bytes.',
                required_bytes=nbytes, limit_bytes=effective_cap,
            )
        with self._lock:
            retry = [rid for rid, block in self._blocks.items() if block.failed_unlink and not block.releasing]
        for rid in retry:
            self._unlink(rid, retry=True)
        with self._lock:
            if self._closed or self.session_dir is None:
                raise ProtocolError(-32000, 'block.unavailable', 'Field exchange session is not enabled.')
            if self._reserved_bytes + nbytes > self.cap_bytes:
                raise ProtocolError(
                    -32000, 'block.busy',
                    'Active exchange reservations leave insufficient session capacity.',
                    required_bytes=nbytes, limit_bytes=self.cap_bytes,
                    reserved_bytes=self._reserved_bytes,
                )
            self._reserved_bytes += nbytes
            return self.session_dir

    def publish_arrays(self, arrays, total_bytes, **options):
        """Stream arrays through the same reservation and rollback path for fields and meshes."""
        def write(stream):
            written = 0
            for array in arrays:
                written += write_array(stream, array)
                del array
            return written

        return self.publish_binary(write, total_bytes, **options)

    def publish_binary(
        self,
        write_stream,
        total_bytes: int,
        *,
        block_cap_bytes: int | None = None,
        job_id: str = '',
        result_id: str = '',
        oversize_code: str = 'block.too_large',
    ) -> str:
        """Atomically reserve, write, link, and register one immutable binary exchange file."""
        if not self.enabled or self.session_dir is None:
            raise ProtocolError(-32000, 'block.unavailable', 'Field exchange session is not enabled.')
        if total_bytes > MAX_SAFE_INT:
            effective_cap = self.cap_bytes if block_cap_bytes is None else min(self.cap_bytes, int(block_cap_bytes))
            raise ProtocolError(
                -32000, oversize_code,
                'Exchange block size exceeds safe integer limit.',
                required_bytes=total_bytes, limit_bytes=effective_cap,
            )
        session_dir = self._reserve(total_bytes, block_cap_bytes=block_cap_bytes, oversize_code=oversize_code)
        reserved = True
        resource_id = ''
        tmp_path: Path | None = None
        final_path: Path | None = None
        tmp_created = False
        linked = False
        try:
            resource_id = secrets.token_hex(16)
            tmp_path = session_dir / f'.tmp-{resource_id}.bin'
            final_path = session_dir / f'{resource_id}.bin'
            try:
                with self._lock:
                    if self._closed:
                        raise ProtocolError(-32000, 'block.unavailable', 'Field exchange session is not enabled.')
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                tmp_created = True
                with os.fdopen(fd, 'wb') as stream:
                    written = write_stream(stream)
                with self._lock:
                    if self._closed:
                        raise ProtocolError(-32000, 'block.unavailable', 'Field exchange session is not enabled.')
                if written != total_bytes or tmp_path.stat().st_size != total_bytes:
                    raise OSError('Written exchange block length does not match descriptor.')
                os.link(tmp_path, final_path)
                linked = True
                tmp_path.unlink()
                tmp_created = False
            except OSError as exc:
                with self._lock:
                    if self._closed:
                        raise ProtocolError(-32000, 'block.unavailable', 'Field exchange session is not enabled.') from exc
                details = {'job_id': job_id} if job_id else {}
                raise ProtocolError(-32000, 'block.io', 'Failed to publish exchange block.', **details) from exc

            with self._lock:
                if self._closed:
                    raise ProtocolError(-32000, 'block.unavailable', 'Field exchange session is not enabled.')
                self._blocks[resource_id] = _BlockEntry(
                    paths=[final_path], byte_length=total_bytes, job_id=job_id, result_id=result_id,
                )
            reserved = False
            rollback = getattr(self._read, 'rollback', None)
            if rollback is not None:
                rollback.callback(self.discard, resource_id)
            return resource_id
        finally:
            if reserved:
                owned: list[Path] = []
                if tmp_created and tmp_path is not None:
                    owned.append(tmp_path)
                if linked and final_path is not None:
                    owned.append(final_path)
                stuck: list[Path] = []
                for path in owned:
                    try:
                        if path.exists():
                            path.unlink()
                    except OSError:
                        stuck.append(path)
                if stuck:
                    with self._lock:
                        if not self._closed:
                            self._blocks[f'failed-{resource_id}'] = _BlockEntry(
                                paths=stuck, byte_length=total_bytes, job_id=job_id,
                                result_id=result_id, failed_unlink=True,
                            )
                else:
                    self._unreserve(total_bytes)
                with self._lock:
                    closed_now = self._closed
                if closed_now:
                    try:
                        session_dir.rmdir()
                    except OSError:
                        pass

    def _unreserve(self, nbytes: int) -> None:
        with self._lock:
            self._reserved_bytes = max(0, self._reserved_bytes - nbytes)

    def _unlink(self, rid, *, retry):
        with self._lock:
            entry = self._blocks.get(rid)
            if entry is None or entry.releasing or (retry and not entry.failed_unlink):
                return False
            entry.releasing = True
        remaining = []
        for path in entry.paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                remaining.append(path)
        with self._lock:
            entry.paths = remaining
            entry.releasing = False
            entry.failed_unlink = bool(remaining)
            if not remaining and self._blocks.get(rid) is entry:
                self._reserved_bytes -= entry.byte_length
                del self._blocks[rid]
        if remaining and not retry:
            raise ProtocolError(-32000, 'block.io', 'Failed to unlink field block.')
        return not remaining

    def _lookup_cached_index(self, desc_sha256: str) -> ResultFieldIndex | None:
        key = getattr(self._read, 'evidence', None), desc_sha256
        with self._lock:
            if self._closed:
                return None
            hit = self._header_cache.get(key)
            if hit is not None:
                self._header_cache.move_to_end(key)
            return hit

    def _put_cached_index(self, index: ResultFieldIndex) -> None:
        with self._lock:
            if self._closed or self.session_dir is None:
                return
            key = getattr(self._read, 'evidence', None), index.descriptor_sha256
            self._header_cache[key] = index
            self._header_cache.move_to_end(key)
            while len(self._header_cache) > _HEADER_CACHE_MAX:
                self._header_cache.popitem(last=False)

    def _validate_job_ready(self, job_snapshot: dict[str, Any]) -> str:
        if not self.enabled or self.session_dir is None:
            raise ProtocolError(-32000, 'block.unavailable', 'Field exchange session is not enabled.')

        job_id = job_snapshot['job_id']
        if job_snapshot.get('route') not in ('run.full', 'run.resume') or job_snapshot.get('state') != 'completed':
            raise ProtocolError(
                -32000, 'result.not_ready',
                'Field block export requires a completed run.full or run.resume job.',
                job_id=job_id,
            )
        return job_id

    def _validate_header_and_metrics(
        self,
        job_id: str,
        header: Any,
        metrics: Any,
        *,
        expected_result_id: str | None = None,
    ) -> tuple[str, list[str], list[int], list[tuple[str, np.ndarray]]]:
        result_id = str(header.result_id)
        if expected_result_id is not None and result_id != expected_result_id:
            raise ProtocolError(
                -32000, 'result.identity_mismatch',
                'Expected result_id does not match saved result header.',
                job_id=job_id,
            )
        if str(metrics.source_result_id) != result_id:
            raise ProtocolError(
                -32000, 'result.identity_mismatch',
                'Saved metrics source_result_id does not match saved result header.',
                job_id=job_id,
            )

        axis_order = list(header.grid.get('axis_order', ()))
        if axis_order not in (['x', 'y'], ['x', 'y', 'z']) or header.grid.get('length_unit') != 'm':
            raise ProtocolError(-32000, 'result.invalid', 'Unsupported result grid axis_order or length_unit.', job_id=job_id)

        edge_arrays: list[tuple[str, np.ndarray]] = []
        cell_shape: list[int] = []
        for axis in axis_order:
            widths = np.asarray(header.grid['d' + axis], dtype=np.float64)
            stored_raw = header.grid.get(axis + '_edges')
            if stored_raw is None:
                raise ProtocolError(-32000, 'result.invalid', f'Missing stored grid edges on axis {axis}.', job_id=job_id)
            stored_edges = np.asarray(stored_raw, dtype='<f8')
            if widths.ndim != 1 or widths.size < 1 or not np.isfinite(widths).all() or np.any(widths <= 0.0):
                raise ProtocolError(-32000, 'result.invalid', f'Invalid grid spacing on axis {axis}.', job_id=job_id)
            if (stored_edges.ndim != 1 or stored_edges.size != widths.size + 1
                    or not np.isfinite(stored_edges).all() or stored_edges[0] != 0.0
                    or not np.all(np.diff(stored_edges) > 0.0)):
                raise ProtocolError(-32000, 'result.invalid', f'Invalid stored grid edges on axis {axis}.', job_id=job_id)
            reconstructed = np.r_[0.0, np.cumsum(widths)].astype('<f8', copy=False)
            if not np.array_equal(stored_edges, reconstructed):
                raise ProtocolError(-32000, 'result.invalid', f'Stored grid edges disagree with widths on axis {axis}.', job_id=job_id)
            edge_arrays.append((axis, np.ascontiguousarray(stored_edges, dtype='<f8')))
            cell_shape.append(int(widths.size))

        return result_id, axis_order, cell_shape, edge_arrays

    def _validate_header_field(
        self,
        header: Any,
        *,
        job_id: str,
        name: str,
        unit: str,
        axis_order: list[str],
    ) -> None:
        if name not in header.available_fields:
            raise ProtocolError(-32000, 'result.field_missing', f'Required field {name} is missing.', job_id=job_id, field=name)
        meta = header.field_metadata.get(name) or {}
        if meta.get('unit') != unit or meta.get('location') != 'cell' or list(meta.get('axes', ())) != axis_order:
            raise ProtocolError(-32000, 'result.invalid', f'Invalid field metadata for {name}.', job_id=job_id, field=name)

    def _load_validated_field(
        self,
        reader: Any,
        header: Any,
        *,
        job_id: str,
        result_id: str,
        name: str,
        unit: str,
        axis_order: list[str],
        cell_shape: list[int],
        edge_arrays: list[tuple[str, np.ndarray]],
        nonnegative: bool = False,
    ) -> np.ndarray:
        try:
            sel = reader.load_field(name)
        except KeyError as exc:
            raise ProtocolError(-32000, 'result.field_missing', f'Required field {name} is missing.', job_id=job_id, field=name) from exc
        except Exception as exc:
            raise ProtocolError(-32000, 'result.invalid', f'Failed to read field {name}.', job_id=job_id, field=name) from exc
        if str(sel.source_result_id) != result_id:
            raise ProtocolError(-32000, 'result.identity_mismatch', f'Field {name} identity disagrees with header.', job_id=job_id, field=name)
        if sel.unit != unit or sel.association != 'cell' or list(sel.axes) != axis_order or list(sel.shape) != cell_shape:
            raise ProtocolError(-32000, 'result.invalid', f'Field {name} layout disagrees with header.', job_id=job_id, field=name)
        if (sel.grid.get('length_unit') != 'm'
                or list(sel.grid.get('axis_order', ())) != axis_order
                or any(
                    not np.array_equal(np.asarray(sel.grid.get(axis + '_edges'), dtype='<f8'), expected_edges)
                    or not np.array_equal(np.asarray(sel.grid.get('d' + axis), dtype=np.float64), np.asarray(header.grid['d' + axis], dtype=np.float64))
                    for axis, expected_edges in edge_arrays
                )):
            raise ProtocolError(-32000, 'result.invalid', f'Field {name} grid edges disagree with header.', job_id=job_id, field=name)
        arr = np.ascontiguousarray(sel.values, dtype='<f8')
        if not np.isfinite(arr).all():
            raise ProtocolError(-32000, 'result.invalid', f'Field {name} contains non-finite values.', job_id=job_id, field=name)
        if nonnegative and np.any(arr < 0.0):
            raise ProtocolError(-32000, 'result.invalid', f'Field {name} contains negative values.', job_id=job_id, field=name)
        return arr

    def _load_metrics(self, job_id: str, metrics_path: Path):
        try:
            return load_metrics(metrics_path)
        except Exception as exc:
            raise ProtocolError(-32000, 'result.invalid', 'Failed to read saved result metadata.', job_id=job_id) from exc

    @contextmanager
    def open_fields(self, result_path: Path, job_id: str):
        """Cache only the validated index after a successful selection."""
        with ExitStack() as stack:
            try:
                reader = stack.enter_context(open_result_fields(
                    result_path, include_model_parameters=False, lookup_index=self._lookup_cached_index,
                ))
            except Exception as exc:
                raise ProtocolError(-32000, 'result.invalid', 'Failed to read saved result metadata.', job_id=job_id) from exc
            yield reader
            if not reader.from_cache:
                self._put_cached_index(reader.index)

    def export_job(self, job_snapshot: dict[str, Any], *, expected_result_id: str | None = None) -> dict[str, Any]:
        job_id = self._validate_job_ready(job_snapshot)
        with open_verified_archive_outputs(job_snapshot, field_read=True) as (result_path, metrics_path):
            return self.verified_block(job_id, result_path, metrics_path, expected_result_id)

    @staticmethod
    def validate_speed(reader, job_id, side, check=lambda: None):
        """Compare a stored 3D speed with its cell velocity in bounded slabs."""
        names = [c + side for c in ('uc', 'vc', 'wc', 'vmag_')]
        scale, error = 1., 0.
        for u, v, w, stored in reader.iter_cell_slabs(names, 'm/s'):
            check()
            norm = np.hypot(np.hypot(u, v), w)
            if not np.isfinite(norm).all() or not np.isfinite(stored).all() or np.any(stored < 0):
                raise ProtocolError(-32000, 'result.invalid', 'Invalid cell velocity.', job_id=job_id)
            scale = max(scale, float(np.max(stored)))
            error = max(error, float(np.max(np.abs(norm - stored))))
        if error > VELOCITY_MAGNITUDE_RTOL * scale:
            raise ProtocolError(-32000, 'result.invalid', 'Stored speed disagrees with velocity.', job_id=job_id)

    def verified_block(self, job_id, result_path, metrics_path, expected_result_id):
        """Use the caller's verified, pinned output pair."""
        metrics = self._load_metrics(job_id, metrics_path)
        with self.open_fields(result_path, job_id) as reader:
            header = reader.header
            result_id, axis_order, cell_shape, edge_arrays = self._validate_header_and_metrics(
                job_id, header, metrics, expected_result_id=expected_result_id,
            )
            dimension = len(axis_order)

            for name in REQUIRED_FIELDS:
                self._validate_header_field(header, job_id=job_id, name=name, unit='K', axis_order=axis_order)

            # Checked size calculation BEFORE reading any field arrays or writing bytes.
            edge_count = sum(n + 1 for n in cell_shape)
            cell_count = math.prod(cell_shape)
            total_values = edge_count + len(REQUIRED_FIELDS) * cell_count
            total_bytes = total_values * 8
            if total_bytes > MAX_SAFE_INT:
                raise ProtocolError(
                    -32000, 'block.too_large',
                    'Field block size exceeds safe integer limit.',
                    required_bytes=total_bytes, limit_bytes=min(self.cap_bytes, FIELD_BLOCK_CAP_BYTES),
                )

            edges_desc: list[dict[str, Any]] = []
            fields_desc: list[dict[str, Any]] = []

            def arrays():
                offset = 0
                for axis, arr in edge_arrays:
                    edges_desc.append({'axis': axis, 'shape': [int(arr.size)], 'offset_bytes': offset})
                    offset += arr.nbytes
                    yield arr
                    del arr
                for name in REQUIRED_FIELDS:
                    arr = self._load_validated_field(
                        reader, header,
                        job_id=job_id, result_id=result_id, name=name, unit='K',
                        axis_order=axis_order, cell_shape=cell_shape, edge_arrays=edge_arrays,
                    )
                    fields_desc.append({
                        'name': name, 'unit': 'K', 'association': 'cell-centered',
                        'component': None, 'shape': list(cell_shape), 'offset_bytes': offset,
                    })
                    offset += arr.nbytes
                    yield arr
                    del arr

            resource_id = self.publish_arrays(
                arrays(), total_bytes,
                block_cap_bytes=FIELD_BLOCK_CAP_BYTES, job_id=job_id, result_id=result_id,
            )
            return {
                'format': FORMAT,
                'resource_id': resource_id,
                'job_id': job_id,
                'result_id': result_id,
                'schema_version': str(header.schema_version),
                'backend_version': str(header.backend_version),
                'dimension': dimension,
                'axis_order': axis_order,
                'cell_shape': cell_shape,
                'length_unit': 'm',
                'dtype': 'float64-le',
                'order': 'C',
                'byte_length': total_bytes,
                'edges': edges_desc,
                'fields': fields_desc,
            }

    def export_group(
        self,
        job_snapshot: dict[str, Any],
        *,
        expected_result_id: str,
        group: str,
    ) -> dict[str, Any]:
        if not isinstance(expected_result_id, str) or not expected_result_id:
            raise ProtocolError(
                -32602, 'protocol.invalid_arguments',
                'params.expected_result_id: nonempty string required',
                path='params.expected_result_id',
            )
        if not isinstance(group, str) or group not in FIELD_GROUPS:
            raise ProtocolError(
                -32602, 'protocol.invalid_arguments',
                f'params.group: expected one of {sorted(FIELD_GROUPS)}',
                path='params.group',
            )

        job_id = self._validate_job_ready(job_snapshot)
        with open_verified_archive_outputs(job_snapshot, field_read=True) as (result_path, metrics_path):
            return self.verified_group(job_id, result_path, metrics_path, expected_result_id, group)

    def verified_group(self, job_id, result_path, metrics_path, expected_result_id, group):
        """Use the caller's verified, pinned output pair."""
        if group not in FIELD_GROUPS:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid field group.', path='params.group')
        metrics = self._load_metrics(job_id, metrics_path)
        with self.open_fields(result_path, job_id) as reader:
            header = reader.header
            result_id, axis_order, cell_shape, edge_arrays = self._validate_header_and_metrics(
                job_id, header, metrics, expected_result_id=expected_result_id,
            )
            dimension = len(axis_order)

            side: str | None = None
            if group == 'pressure':
                output_specs = (
                    ('P_report_A', None, 'Pa', 'stored'),
                    ('P_report_B', None, 'Pa', 'stored'),
                )
                for name, _, unit, _ in output_specs:
                    self._validate_header_field(header, job_id=job_id, name=name, unit=unit, axis_order=axis_order)
            elif group == 'speed':
                if dimension == 2:
                    output_specs = (
                        ('vmag_A', None, 'm/s', 'derived_2d_hypot'),
                        ('vmag_B', None, 'm/s', 'derived_2d_hypot'),
                    )
                    for src in ('ucA', 'vcA', 'ucB', 'vcB'):
                        self._validate_header_field(header, job_id=job_id, name=src, unit='m/s', axis_order=axis_order)
                else:
                    output_specs = (
                        ('vmag_A', None, 'm/s', 'stored_3d'),
                        ('vmag_B', None, 'm/s', 'stored_3d'),
                    )
                    for name, _, unit, _ in output_specs:
                        self._validate_header_field(header, job_id=job_id, name=name, unit=unit, axis_order=axis_order)
            else:
                side = 'A' if group == 'velocity_A' else 'B'
                axes_comp = (('uc', 'x'), ('vc', 'y')) if dimension == 2 else (('uc', 'x'), ('vc', 'y'), ('wc', 'z'))
                output_specs = tuple((f'{prefix}{side}', comp, 'm/s', 'stored') for prefix, comp in axes_comp)
                for name, _, unit, _ in output_specs:
                    self._validate_header_field(header, job_id=job_id, name=name, unit=unit, axis_order=axis_order)
                if dimension == 3 and f'vmag_{side}' in header.available_fields:
                    self._validate_header_field(header, job_id=job_id, name=f'vmag_{side}', unit='m/s', axis_order=axis_order)

            edge_count = sum(n + 1 for n in cell_shape)
            cell_count = math.prod(cell_shape)
            total_values = edge_count + len(output_specs) * cell_count
            total_bytes = total_values * 8
            if total_bytes > MAX_SAFE_INT:
                raise ProtocolError(
                    -32000, 'block.too_large',
                    'Field block size exceeds safe integer limit.',
                    required_bytes=total_bytes, limit_bytes=min(self.cap_bytes, FIELD_BLOCK_CAP_BYTES),
                )

            edges_desc: list[dict[str, Any]] = []
            fields_desc: list[dict[str, Any]] = []

            def _load_one(name: str, unit: str, *, nonnegative: bool = False) -> np.ndarray:
                return self._load_validated_field(
                    reader, header,
                    job_id=job_id, result_id=result_id, name=name, unit=unit,
                    axis_order=axis_order, cell_shape=cell_shape, edge_arrays=edge_arrays,
                    nonnegative=nonnegative,
                )

            def arrays():
                offset = 0
                for axis, arr in edge_arrays:
                    edges_desc.append({'axis': axis, 'shape': [int(arr.size)], 'offset_bytes': offset})
                    offset += arr.nbytes
                    yield arr
                    del arr

                check_norm = side is not None and dimension == 3 and f'vmag_{side}' in header.available_fields
                norm = None
                for name, comp, unit, prov in output_specs:
                    if prov == 'derived_2d_hypot':
                        suffix = name[-1]
                        arr = np.hypot(_load_one('uc' + suffix, unit), _load_one('vc' + suffix, unit))
                        if not np.isfinite(arr).all() or np.any(arr < 0.0):
                            raise ProtocolError(
                                -32000, 'result.invalid', f'Derived field {name} contains invalid values.',
                                job_id=job_id, field=name,
                            )
                    else:
                        if group == 'speed' and dimension == 3:
                            self.validate_speed(reader, job_id, name[-1])
                        arr = _load_one(name, unit, nonnegative=group == 'speed')
                    if check_norm:
                        if norm is None:
                            norm = arr.copy()
                        else:
                            np.hypot(norm, arr, out=norm)
                    fields_desc.append({
                        'name': name,
                        'unit': unit,
                        'association': 'cell-centered',
                        'component': comp,
                        'provenance': prov,
                        'shape': list(cell_shape),
                        'offset_bytes': offset,
                    })
                    offset += arr.nbytes
                    yield arr
                    del arr
                if norm is not None:
                    stored = _load_one(f'vmag_{side}', 'm/s', nonnegative=True)
                    np.subtract(norm, stored, out=norm)
                    np.abs(norm, out=norm)
                    max_diff = float(np.max(norm)) if norm.size else 0.0
                    scale = max(1.0, float(np.max(stored))) if stored.size else 1.0
                    if not math.isfinite(max_diff) or max_diff > VELOCITY_MAGNITUDE_RTOL * scale:
                        raise ProtocolError(
                            -32000, 'result.invalid',
                            f'Stored vmag_{side} disagrees with velocity component norm.',
                            job_id=job_id, field=f'vmag_{side}',
                        )

            resource_id = self.publish_arrays(
                arrays(), total_bytes,
                block_cap_bytes=FIELD_BLOCK_CAP_BYTES, job_id=job_id, result_id=result_id,
            )
            return {
                'format': GROUP_FORMAT,
                'resource_id': resource_id,
                'job_id': job_id,
                'result_id': result_id,
                'schema_version': str(header.schema_version),
                'backend_version': str(header.backend_version),
                'group': group,
                'side': side,
                'dimension': dimension,
                'axis_order': axis_order,
                'cell_shape': cell_shape,
                'length_unit': 'm',
                'dtype': 'float64-le',
                'order': 'C',
                'byte_length': total_bytes,
                'edges': edges_desc,
                'fields': fields_desc,
            }

    def release(self, resource_id: str) -> dict[str, bool]:
        if not isinstance(resource_id, str) or not _HEX32_RE.match(resource_id):
            raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.resource_id: expected 32 lowercase hex digits', path='params.resource_id')
        return {'released': self._unlink(resource_id, retry=False)}

    def discard(self, resource_id: str) -> None:
        """Keep a failed unlink charged for retry. Preserve the original read error."""
        try:
            self.release(resource_id)
        except ProtocolError:
            pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._blocks.clear()
            self._header_cache.clear()
            self._reserved_bytes = 0
        session_dir = self.session_dir
        all_removed = True
        if session_dir is not None and session_dir.exists():
            try:
                entries = list(session_dir.iterdir())
            except OSError:
                entries = []
                all_removed = False
            for entry in entries:
                if entry.name == 'session.lock':
                    continue
                try:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink(missing_ok=True)
                except OSError:
                    all_removed = False
        if self._lock_cm is not None:
            try:
                self._lock_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._lock_cm = None
        if session_dir is not None and session_dir.exists():
            if all_removed:
                try:
                    remaining = [e for e in session_dir.iterdir() if e.name != 'session.lock']
                except OSError:
                    remaining = [None]
                if not remaining:
                    try:
                        (session_dir / 'session.lock').unlink(missing_ok=True)
                        session_dir.rmdir()
                    except OSError:
                        pass
            self.session_dir = None
            self.session_token = None


def export_field_block(service, *, job_id, expected_result_id=None):
    if not isinstance(job_id, str) or not job_id:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.job_id: nonempty string required', path='params.job_id')
    if expected_result_id is not None and (not isinstance(expected_result_id, str) or not expected_result_id):
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.expected_result_id: nonempty string required', path='params.expected_result_id')
    snapshot = service.store.get(job_id).snapshot()
    return service.exchange.export_job(snapshot, expected_result_id=expected_result_id)


def export_field_group(service, *, job_id, expected_result_id, group):
    if not isinstance(job_id, str) or not job_id:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.job_id: nonempty string required', path='params.job_id')
    if not isinstance(expected_result_id, str) or not expected_result_id:
        raise ProtocolError(-32602, 'protocol.invalid_arguments', 'params.expected_result_id: nonempty string required', path='params.expected_result_id')
    if not isinstance(group, str) or group not in FIELD_GROUPS:
        raise ProtocolError(
            -32602, 'protocol.invalid_arguments',
            f'params.group: expected one of {sorted(FIELD_GROUPS)}',
            path='params.group',
        )
    snapshot = service.store.get(job_id).snapshot()
    return service.exchange.export_group(snapshot, expected_result_id=expected_result_id, group=group)


def release_block(service, *, resource_id):
    return service.exchange.release(resource_id)
