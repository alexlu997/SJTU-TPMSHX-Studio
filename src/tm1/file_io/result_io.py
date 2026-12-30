from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields as dataclass_fields
import hashlib
import json
from types import SimpleNamespace
from typing import Any

import numpy as np

from tm1.data_types.field_result import FieldResult, validate_field_result_invariants
from tm1.data_types.model_refs import ModelRef, freeze_mapping, freeze_value
from tm1.data_types.persistence_validation import validate_grid, validate_result
from .hdf5_data import (
    ArrayDescriptor,
    _decode,
    read_record,
    read_record_selection,
    read_validated_array,
    validate_array_metadata,
    validate_record_file,
    write_record,
)

_DESIGN_FIELD_UNITS: dict[str, str] = {
    'L_field_m': 'm',
    't_field_m': 'm',
}

@dataclass(frozen=True)
class SelectedResultField:

    source_result_id: str
    name: str
    values: np.ndarray
    unit: str
    grid: Mapping[str, Any]
    axes: tuple[str, ...]
    association: str
    shape: tuple[int, ...]
    dtype: np.dtype[Any]
    state: str

@dataclass(frozen=True)
class ResultHeader:

    result_id: str
    case_id: str
    backend_id: str
    schema_version: str
    backend_version: str
    grid: Mapping[str, Any]
    available_fields: tuple[str, ...]
    available_design_fields: tuple[str, ...]
    field_metadata: Mapping[str, Any]
    run_status: Mapping[str, Any]
    metadata: Mapping[str, Any]
    model_refs: tuple[ModelRef, ...]

def _validate_selected_result_data(data: dict[str, Any]) -> tuple[int, ...]:
    record = SimpleNamespace(**data)
    validate_field_result_invariants(record, freeze=False, preserved_types=(ArrayDescriptor,))
    validate_result(record, allow_descriptors=True)
    grid = data['grid']
    return tuple(len(grid['d' + axis]) for axis in grid['axis_order'])

def save_result(result, path):
    validate_result(result)
    return write_record(path, result, 'FieldResult')

def load_result(path):
    return validate_result(read_record(path, FieldResult, 'FieldResult'))

def load_result_field(path, field_name: str) -> SelectedResultField:
    if not isinstance(field_name, str) or not field_name:
        raise ValueError('field_name must be a non-empty string')
    data = read_record_selection(
        path,
        FieldResult,
        'FieldResult',
        load_array=lambda node: node[:1] == ('grid',) or node == ('fields', field_name),
    )
    _validate_selected_result_data(data)
    if field_name not in data['fields']:
        raise KeyError(field_name)
    raw = data['fields'][field_name]
    if not isinstance(raw, np.ndarray):
        raise ValueError(f'field {field_name} must be a numeric array')
    values = freeze_value(raw)
    grid = freeze_mapping(data['grid'])
    meta = data['field_metadata'][field_name]
    return SelectedResultField(
        source_result_id=str(data['result_id']),
        name=field_name,
        values=values,
        unit=str(meta['unit']),
        grid=grid,
        axes=tuple(meta['axes']),
        association=str(meta['location']),
        shape=values.shape,
        dtype=values.dtype,
        state=str(meta['state']),
    )

def load_result_design_field(path, field_name: str) -> SelectedResultField:
    if not isinstance(field_name, str) or not field_name:
        raise ValueError('field_name must be a non-empty string')
    with open_result_fields(path, include_model_parameters=True) as reader:
        return reader.load_design_field(field_name)

def load_result_header(path, *, include_model_parameters: bool = True) -> ResultHeader:
    data = read_record_selection(
        path,
        FieldResult,
        'FieldResult',
        load_array=lambda node: node[:1] == ('grid',),
        include_model_parameters=include_model_parameters,
    )
    return _build_header(data, _validate_selected_result_data(data))


def _build_header(data: dict[str, Any], grid_shape: tuple[int, ...]) -> ResultHeader:
    design_fields = data['metadata'].get('design_fields')
    available_design: tuple[str, ...] = ()
    if isinstance(design_fields, Mapping):
        available_design = tuple(
            key
            for key, item in design_fields.items()
            if key in _DESIGN_FIELD_UNITS
            and isinstance(item, (np.ndarray, ArrayDescriptor))
            and item.shape == grid_shape
        )
    return ResultHeader(
        result_id=str(data['result_id']),
        case_id=str(data['case_id']),
        backend_id=str(data['backend_id']),
        schema_version=str(data['schema_version']),
        backend_version=str(data['backend_version']),
        grid=freeze_mapping(data['grid']),
        available_fields=tuple(data['fields']),
        available_design_fields=available_design,
        field_metadata=freeze_mapping(data['field_metadata']),
        run_status=freeze_mapping(data['run_status'], preserved_types=(ArrayDescriptor,)),
        metadata=freeze_mapping(data['metadata'], preserved_types=(ArrayDescriptor,)),
        model_refs=tuple(data['model_refs']),
    )


@dataclass(frozen=True)
class ResultFieldIndex:
    """Content-bound validated FieldResult metadata and HDF5 array specs (without heavy diagnostics)."""

    descriptor_sha256: str
    include_model_parameters: bool
    result_id: str
    schema_version: str
    backend_version: str
    available_fields: tuple[str, ...]
    field_metadata: Mapping[str, Any]
    grid_meta: Mapping[str, Any]
    grid_array_specs: Mapping[str, Mapping[str, Any]]
    field_specs: Mapping[str, Mapping[str, Any]]
    design_specs: Mapping[str, Mapping[str, Any] | None]
    geometry_parameters: Mapping[str, Any]
    extra_array_specs: tuple[tuple[str, str, tuple[int, ...]], ...]


@dataclass(frozen=True)
class _LiveHeader:
    result_id: str
    schema_version: str
    backend_version: str
    grid: Mapping[str, Any]
    available_fields: tuple[str, ...]
    field_metadata: Mapping[str, Any]
    metadata: Mapping[str, Any]


class ResultFieldReader:
    """Read selected fields from one already-open validated FieldResult HDF5 file."""

    def __init__(
        self,
        source: Any,
        index: ResultFieldIndex,
        grid: Mapping[str, Any],
        h5py_mod: Any,
        *,
        from_cache: bool,
    ):
        self._source = source
        self.index = index
        self.from_cache = from_cache
        self.header = _LiveHeader(
            result_id=index.result_id,
            schema_version=index.schema_version,
            backend_version=index.backend_version,
            grid=grid,
            available_fields=index.available_fields,
            field_metadata=index.field_metadata,
            metadata=freeze_mapping({'parameters': index.geometry_parameters}),
        )
        self._state: dict[str, Any] = {'h5py': h5py_mod}

    def iter_cell_slabs(self, names, unit, *, design=False, limit=65536):
        """Yield matching, bounded cell slabs in x-fastest order."""
        axes = tuple(self.header.grid['axis_order'])
        shape = tuple(len(self.header.grid['d' + axis]) for axis in axes)
        datasets = []
        for name in names:
            if design:
                spec = self.index.design_specs[name]
                if _DESIGN_FIELD_UNITS[name] != unit:
                    raise ValueError('Invalid design unit')
            else:
                spec = self.index.field_specs[name]
                meta = self.header.field_metadata[name]
                if (meta['unit'] != unit or meta['location'] != 'cell'
                        or tuple(meta['axes']) != axes):
                    raise ValueError('Invalid field layout')
            if spec is None or tuple(spec['shape']) != shape:
                raise ValueError('Field shape disagrees with grid')
            datasets.append(validate_array_metadata(self._source, spec, state=self._state))
        nx, ny = shape[:2]
        nz = shape[2] if len(shape) == 3 else 1
        rows = max(1, limit // nx)
        planes = max(1, limit // (nx * ny))
        for z in range(0, nz, planes):
            for y in range(0, ny, rows):
                for x in range(0, nx, limit):
                    slab = (slice(x, x + limit), slice(y, y + rows), slice(z, z + planes))
                    yield tuple(np.asarray(d[slab[:len(shape)]], dtype='<f8').ravel(order='F')
                                for d in datasets)

    def load_design_field(self, field_name: str) -> SelectedResultField:
        if not isinstance(field_name, str) or not field_name:
            raise ValueError('field_name must be a non-empty string')
        unit = _DESIGN_FIELD_UNITS[field_name]
        spec = self.index.design_specs[field_name]
        grid = self.header.grid
        axes = tuple(grid['axis_order'])
        shape = tuple(len(grid['d' + axis]) for axis in axes)
        if spec is None or tuple(spec['shape']) != shape:
            raise ValueError(f'design field {field_name} shape disagrees with grid')
        raw = read_validated_array(self._source, spec, state=self._state)
        if not isinstance(raw, np.ndarray) or raw.shape != shape:
            raise ValueError(f'design field {field_name} shape disagrees with grid')
        return SelectedResultField(
            source_result_id=self.header.result_id, name=field_name, values=freeze_value(raw),
            unit=unit, grid=grid, axes=axes, association='cell', shape=shape, dtype=raw.dtype, state='design',
        )

    def load_field(self, field_name: str) -> SelectedResultField:
        if not isinstance(field_name, str) or not field_name:
            raise ValueError('field_name must be a non-empty string')
        if field_name not in self.index.field_specs:
            raise KeyError(field_name)
        raw = read_validated_array(self._source, self.index.field_specs[field_name], state=self._state)
        if not isinstance(raw, np.ndarray):
            raise ValueError(f'field {field_name} must be a numeric array')
        values = freeze_value(raw)
        meta = self.header.field_metadata[field_name]
        return SelectedResultField(
            source_result_id=self.header.result_id,
            name=field_name,
            values=values,
            unit=str(meta['unit']),
            grid=self.header.grid,
            axes=tuple(meta['axes']),
            association=str(meta['location']),
            shape=values.shape,
            dtype=values.dtype,
            state=str(meta['state']),
        )


def _read_descriptor_bytes(dataset: Any, h5py_mod: Any) -> bytes:
    if dataset.shape != () or h5py_mod.check_string_dtype(dataset.dtype) is None:
        raise ValueError('descriptor must be a scalar UTF-8 string dataset')
    raw = dataset[()]
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        return raw.encode('utf-8')
    if isinstance(raw, np.bytes_):
        return bytes(raw)
    raise ValueError('descriptor must contain UTF-8 string data')


def _parse_descriptor(raw_bytes: bytes) -> Any:
    return json.loads(raw_bytes.decode('utf-8'))


def _load_live_grid(source: Any, index: ResultFieldIndex, state: dict[str, Any]) -> Mapping[str, Any]:
    grid: dict[str, Any] = dict(index.grid_meta)
    for key, spec in index.grid_array_specs.items():
        raw = read_validated_array(source, spec, state=state)
        if not isinstance(raw, np.ndarray):
            raise ValueError(f'grid entry {key} must be a numeric array')
        grid[key] = raw
    validate_grid(grid)
    return freeze_mapping(grid)


@contextmanager
def open_result_fields(
    path,
    *,
    include_model_parameters: bool = False,
    lookup_index: Callable[[str], ResultFieldIndex | None] | None = None,
):
    """Open a FieldResult HDF5 once, verify raw descriptor SHA-256 and live grid arrays, and load fields lazily."""
    import h5py
    with h5py.File(path, 'r') as source:
        dataset = validate_record_file(source, 'FieldResult')
        raw_bytes = _read_descriptor_bytes(dataset, h5py)
        desc_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        state: dict[str, Any] = {'h5py': h5py, 'include_model_parameters': include_model_parameters}
        cached = lookup_index(desc_sha256) if lookup_index is not None else None
        if (cached is not None and cached.descriptor_sha256 == desc_sha256
                and cached.include_model_parameters == include_model_parameters):
            grid = _load_live_grid(source, cached, state)
            for name, dtype_str, shape in cached.extra_array_specs:
                validate_array_metadata(source, {'array': name, 'dtype': dtype_str, 'shape': shape}, state=state)
            yield ResultFieldReader(source, cached, grid, h5py, from_cache=True)
            return

        collected_specs: dict[tuple[str, str, tuple[int, ...]], None] = {}
        state['array_specs'] = collected_specs
        descriptor = _parse_descriptor(raw_bytes)
        data = _decode(
            descriptor,
            source,
            load_array=lambda node: node[:1] == ('grid',),
            state=state,
        )
        expected = {item.name for item in dataclass_fields(FieldResult)}
        if not isinstance(data, dict) or set(data) != expected:
            raise ValueError('record fields are missing or unknown')
        grid_shape = _validate_selected_result_data(data)
        header = _build_header(data, grid_shape)

        raw_fields = descriptor['mapping']['fields']['mapping']
        field_specs = {
            name: freeze_mapping(spec)
            for name, spec in raw_fields.items()
            if isinstance(spec, dict) and set(spec) == {'array', 'dtype', 'shape'}
        }
        if set(field_specs) != set(header.available_fields):
            raise ValueError('field array descriptors disagree with header fields')

        parameters = header.metadata.get('parameters')
        geometry = {
            key: parameters[key] for key in ('tpms_type', 'delta_levelset')
            if isinstance(parameters, Mapping) and isinstance(parameters.get(key), (str, int, float))
        }
        if isinstance(parameters, Mapping) and isinstance(parameters.get('desktop_hx_v1'), bool):
            geometry['desktop_hx_v1'] = parameters['desktop_hx_v1']
        design_specs = {}
        design = header.metadata.get('design_fields')
        if isinstance(design, Mapping):
            raw_design = descriptor['mapping']['metadata']['mapping']['design_fields']['mapping']
            for key in _DESIGN_FIELD_UNITS:
                if key in design:
                    design_specs[key] = raw_design[key] if key in header.available_design_fields else None

        raw_grid = descriptor['mapping']['grid']['mapping']
        grid_array_specs: dict[str, Mapping[str, Any]] = {}
        grid_meta: dict[str, Any] = {}
        grid_spec_keys: set[tuple[str, str, tuple[int, ...]]] = set()
        for key, item in raw_grid.items():
            if isinstance(item, dict) and set(item) == {'array', 'dtype', 'shape'}:
                grid_array_specs[key] = freeze_mapping(item)
                grid_spec_keys.add((item['array'], item['dtype'], tuple(item['shape'])))
            else:
                grid_meta[key] = header.grid[key]
        extra_array_specs = tuple(spec for spec in collected_specs if spec not in grid_spec_keys)
        index = ResultFieldIndex(
            descriptor_sha256=desc_sha256,
            include_model_parameters=include_model_parameters,
            result_id=header.result_id,
            schema_version=header.schema_version,
            backend_version=header.backend_version,
            available_fields=header.available_fields,
            field_metadata=header.field_metadata,
            grid_meta=freeze_mapping(grid_meta),
            grid_array_specs=freeze_mapping(grid_array_specs),
            field_specs=freeze_mapping(field_specs),
            design_specs=freeze_mapping(design_specs),
            geometry_parameters=freeze_mapping(geometry),
            extra_array_specs=extra_array_specs,
        )
        yield ResultFieldReader(source, index, header.grid, h5py, from_cache=False)
