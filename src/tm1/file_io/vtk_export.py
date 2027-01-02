"""Stream VTK XML to a seekable binary file. Do not load a VTK runtime."""

from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
import json
import math
import re
import struct
import zlib

import numpy as np

from tm1._version import __version__

BLOCK = 32768
CHUNK = 65536
MAX_BYTES = 2 << 30
SCALARS = dict(Ta="K", Tb="K", Ts="K", P_report_A="Pa", P_report_B="Pa", vmag_A="m/s", vmag_B="m/s")
VECTORS = dict(velocity_A="m/s", velocity_B="m/s")
DESIGN = dict(L_field_m="m", t_field_m="m")
TYPES = dict(vtr="RectilinearGrid", vti="ImageData", vtu="UnstructuredGrid")
DTYPES = dict(Float64="<f8", Int64="<i8", UInt8="u1")


class ExportError(ValueError):
    """Use a stable error code at the desktop boundary."""


@dataclass
class _Array:
    name: str
    kind: str
    size: int
    components: int
    chunks: Iterable
    offset: int = 0

    @property
    def nbytes(self):
        return self.size * self.components * np.dtype(DTYPES[self.kind]).itemsize

    def tag(self):
        tuples = f' NumberOfTuples="{self.size}"' if self.name == "tm1_json" else ""
        # Fixed width lets us update all offsets after compression.
        offset = f'offset="{self.offset}"'
        return (f'<DataArray type="{self.kind}" Name="{self.name}" NumberOfComponents="{self.components}"'
                f'{tuples} format="appended" {offset:30s}/>')


def _write_array(stream, array, compressed, cancel):
    total = 0
    nblocks, tail = divmod(array.nbytes, BLOCK)
    nblocks += bool(tail)
    if compressed:
        stream.write(struct.pack("<QQQ", nblocks, BLOCK, tail))
        table = stream.tell()
        stream.seek(nblocks * 8, 1)
        sizes = []
        pending = bytearray()
    else:
        stream.write(struct.pack("<Q", array.nbytes))
    for chunk in array.chunks:
        cancel()
        data = np.ascontiguousarray(chunk, dtype=DTYPES[array.kind])
        if not np.isfinite(data).all():
            raise ExportError("invalid_field")
        raw = memoryview(data).cast("B")
        total += len(raw)
        if not compressed:
            stream.write(raw)
            continue
        while raw:
            take = min(BLOCK - len(pending), len(raw))
            pending.extend(raw[:take])
            raw = raw[take:]
            if len(pending) == BLOCK:
                sizes.append(stream.write(zlib.compress(pending)))
                pending.clear()
    if total != array.nbytes or not total:
        raise ExportError("invalid_size")
    if compressed:
        if pending:
            sizes.append(stream.write(zlib.compress(pending)))
        end = stream.tell()
        stream.seek(table)
        stream.write(struct.pack(f"<{nblocks}Q", *sizes))
        stream.seek(end)


def _uniform(edges):
    span = edges[-1] - edges[0]
    step = span / (len(edges) - 1)
    rebuilt = edges[0] + np.arange(len(edges)) * step
    if (not math.isfinite(step) or step <= 0 or np.max(np.abs(np.diff(edges) - step)) > 1e-12 * step
            or np.max(np.abs(edges - rebuilt)) > 1e-12 * span):
        raise ExportError("nonuniform_grid")
    return float(step)


def _volume(reader, name, unit, dim):
    vector = name in VECTORS
    derive = name.startswith("vmag_") and dim == 2
    names = [prefix + name[-1] for prefix in ("uc", "vc", "wc")[:dim]] if vector or derive else [name]
    for values in reader.iter_cell_slabs(names, unit, design=name in DESIGN):
        if vector:
            yield np.column_stack(values if dim == 3 else (*values, np.zeros_like(values[0])))
        elif derive:
            yield np.hypot(*values)
        else:
            if name.startswith("vmag_") and (values[0] < 0).any():
                raise ExportError("invalid_field")
            yield values[0]


def _chunks(a):
    for start in range(0, len(a), CHUNK):
        yield a[start:start + CHUNK]


def _samples(reader, name, unit, centers, mesh):
    from tm1.postprocess.lattice_mesh import trilinear_sample_cell_field

    field = reader.load_field(name)
    if (field.unit != unit or field.association != "cell" or field.source_result_id != reader.header.result_id
            or tuple(field.axes) != tuple("xyz") or tuple(field.shape) != tuple(map(len, centers))
            or not np.isfinite(field.values).all() or name.startswith("vmag_") and (field.values < 0).any()):
        raise ExportError("invalid_field")
    for positions in _chunks(mesh.positions):
        yield trilinear_sample_cell_field(field.values, centers, positions)


def _vertices(mesh, normals=False):
    upper = np.asarray(mesh.domain_m) * (1 + np.finfo(np.float32).eps)
    for chunk in _chunks(mesh.normals if normals else mesh.positions):
        if normals:
            length = np.linalg.norm(chunk, axis=1)
            if (length < 0.9).any() or (length > 1.1).any():
                raise ExportError("invalid_mesh")
        elif (chunk < 0).any() or (chunk > upper).any():
            raise ExportError("invalid_mesh")
        yield chunk


def _triangles(mesh):
    for ids in _chunks(mesh.indices):
        if ids.dtype.kind not in "ui" or ids.ndim != 2 or ids.shape[1] != 3 or ids.min() < 0 or ids.max() >= mesh.vertex_count:
            raise ExportError("invalid_mesh")
        a, b, c = np.asarray(mesh.positions[ids], dtype=np.float64).transpose(1, 0, 2)
        cross = np.cross(b - a, c - a)
        # At a sharp rim, one smoothed normal can point away from the face.
        alignment = np.einsum("ij,ikj->ik", cross, mesh.normals[ids])
        if (alignment.max(axis=1) <= 0).any():
            raise ExportError("invalid_mesh")
        yield ids


def _provenance(source, reader, edges, fields, mesh, options, study):
    # Never serialize arbitrary metadata, input settings, paths or free-form messages.
    info = {"schema": "tm1.paraview/1", "version": __version__, "result_id": str(reader.header.result_id),
            "source": source["source"], "dimension": len(edges), "length_unit": "m",
            "shape": [len(e) - 1 for e in edges], "axis_order": list("xyz"[:len(edges)]),
            "edges_sha256": [sha256(e.tobytes()).hexdigest() for e in edges],
            "arrays": fields, "design_fields_missing": [k for k in DESIGN if k not in reader.index.design_specs],
            "association": "cell" if mesh is None else "point",
            "result_schema": str(reader.header.schema_version), "backend_version": str(reader.header.backend_version)}
    if info["source"] not in ("history", "study"):
        raise ExportError("invalid_source")
    for key in ("result_id", "backend_version", "result_schema"):
        if not re.fullmatch(r"[a-zA-Z0-9_.+/-]{1,100}", info[key]) or "/" in info[key] and key != "result_schema":
            raise ExportError("invalid_source")
    for key in ("result_sha256", "metrics_sha256", "config_sha256", "pick_sha256", "calibration_sha256",
                "source_sha256"):
        if key in source:
            if not re.fullmatch("[0-9a-f]{64}", source[key]):
                raise ExportError("invalid_source")
            info[key] = source[key]
    if type(source.get("converged")) is bool:
        info["converged"] = source["converged"]
    if source.get("eligibility") in ("accepted", "rejected", "unknown", "eligible", "ineligible"):
        info["eligibility"] = source["eligibility"]
    if study is not None:
        info.update(study)
    if len(edges) == 2:
        info["velocity_z"] = "zero_2d"
        info["speed"] = "hypot_uc_vc"
    if mesh is not None:
        info.update(sampling="cell_center_trilinear_display", phase=options["phase"], detail=options["detail"],
                    sample_shape=list(mesh.sample_shape), phase_plan_sha256=mesh.phase_plan_sha256,
                    wall_rule=mesh.wall_rule, winding="ccw-outward")
    return np.frombuffer(json.dumps(info, separators=(",", ":"), allow_nan=False).encode("utf-8"), dtype="u1")


def write_vtk(stream, reader, options, source, *, mesh=None, cancel=lambda: None, budget=MAX_BYTES):
    """Write one validated field result. Return the public array inventory."""
    return _write_vtk(stream, reader, options, source, mesh, cancel, budget, None)


def stream_sha256(stream, cancel):
    """Hash the final XML and appended data after the writer patches the offsets."""
    stream.seek(0)
    checksum = sha256()
    while chunk := stream.read(128 << 10):
        cancel()
        checksum.update(chunk)
    return checksum.hexdigest()


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                             sort_keys=True).encode("utf-8")).hexdigest()


def _check_official(design, official, gate, shape):
    from tm1.data_types.portable_data import mutable_data

    pick, role, stamp = design["pick"], design.get("role"), design["verified"]
    cert = design.get("certification") or {}
    key = pick["key"]
    if (not isinstance(official, dict) or (role, key["index"]) not in (("baseline", 0), ("candidate", 1))
            or (pick["condition_id"], pick["grid"], pick["variant"]) != ("base", "coarse", "field")
            or cert.get("states", {}).get("recompute") != "passed" or stamp.get("converged") is not True
            or cert.get("evidence_sha256", {}).get(role) != key["row_sha256"]
            or cert.get("design_by_role", {}).get(role) != mutable_data(gate)):
        raise ExportError("invalid_source")
    expected = dict(source="official", role=role, index=key["index"], case_id=stamp["case_id"],
                    result_id=stamp["result_id"], actual_grid=shape, config_sha256=design["config_sha256"],
                    row_sha256=key["row_sha256"])
    if (any(official.get(k) != v for k, v in expected.items())
            or any(official.get("source_hashes", {}).get(k) != stamp[k] for k in ("result_sha256", "metrics_sha256"))
            or _digest({k: v for k, v in official.items() if k != "row_sha256"}) != key["row_sha256"]):
        raise ExportError("invalid_source")


def write_study_vtr(stream, reader, options, *, design, metrics, official=None, calibration_sha256=None,
                    cancel=lambda: None, budget=MAX_BYTES):
    """Write a verified Study selection to an empty, readable stage.

    The caller authorizes the save and pins the verified result and metrics.
    For adjoint results, supply the official row from the checked Study report.
    """
    from tm1.data_types.performance_result import PerformanceResult
    from tm1.file_io.result_io import ResultFieldReader

    if (not isinstance(reader, ResultFieldReader) or not isinstance(metrics, PerformanceResult)
            or not isinstance(design, dict) or not isinstance(design.get("verified"), dict)
            or design["verified"].get("integrity") != "result_verified"):
        raise ExportError("invalid_source")
    if options.get("format") != "vtr" or stream.tell() or stream.seek(0, 2):
        raise ExportError("invalid_options")
    stamp = design["verified"]
    result_id = reader.header.result_id
    pick = design["pick"]
    key = pick["key"]
    gate = metrics.qualification.get("design", {})
    role = "design" if design.get("role") is None else design["role"]
    if (stamp.get("result_id") != result_id or design.get("study_result_id") != result_id
            or metrics.source_result_id != result_id
            or pick["grid"] == "screening" or type(key["index"]) is not int or key["index"] < 0):
        raise ExportError("invalid_source")
    grid = reader.header.grid
    shape = [len(grid["d" + axis]) for axis in grid["axis_order"]]
    diagnostic = gate.get("eligible") is not True
    if role != "design" or official is not None or design.get("certification") is not None:
        _check_official(design, official, gate, shape)
        diagnostic |= design["certification"]["design"].get("eligible") is not True
    study = dict(role=role, grid=shape, diagnostic_only=diagnostic)
    if diagnostic:
        study["limitation_zh"] = "设计资格未通过或未核实。仅限诊断，禁止用于设计放行或制造。"
    source = dict(source="study", result_sha256=stamp["result_sha256"], metrics_sha256=stamp["metrics_sha256"],
                  converged=stamp["converged"], eligibility=gate.get("status", "unknown"),
                  pick_sha256=_digest(pick), config_sha256=design["config_sha256"])
    if calibration_sha256 is not None:
        source["calibration_sha256"] = calibration_sha256
    source["source_sha256"] = _digest(dict(source, **study))
    info = _write_vtk(stream, reader, options, source, None, cancel, budget, study)
    return dict(info, **study, source_sha256=source["source_sha256"], sha256=stream_sha256(stream, cancel))


def _write_vtk(stream, reader, options, source, mesh, cancel, budget, study):
    fmt = options["format"]
    compression = options.get("compression", "none")
    surface = fmt == "vtu"
    units = SCALARS if surface else SCALARS | VECTORS | DESIGN
    fields = options.get("fields")
    if fields is None:
        fields = [key for key in units if key not in DESIGN or key in reader.index.design_specs]
    if (fmt not in TYPES or compression not in ("none", "zlib") or not fields
            or len(set(fields)) != len(fields) or not set(fields) <= units.keys()):
        raise ExportError("invalid_options")
    if set(fields).intersection(DESIGN).difference(reader.index.design_specs):
        raise ExportError("invalid_field")
    grid = reader.header.grid
    axes = tuple(grid["axis_order"])
    if axes not in (tuple("xy"), tuple("xyz")) or grid["length_unit"] != "m":
        raise ExportError("invalid_grid")
    edges = [np.asarray(grid[axis + "_edges"], dtype="<f8") for axis in axes]
    for e in edges:
        if e.ndim != 1 or len(e) < 2 or not np.isfinite(e).all() or not (np.diff(e) > 0).all():
            raise ExportError("invalid_grid")
    dim = len(edges)
    pieces = {}
    inventory = []
    if surface:
        if dim != 3 or len(edges[2]) < 3:
            raise ExportError("not_3d")
        if mesh is None or not mesh.triangle_count or not mesh.vertex_count:
            raise ExportError("empty_phase")
        cells, points = mesh.triangle_count, mesh.vertex_count
        if (mesh.normals.shape != (points, 3) or mesh.positions.shape != (points, 3)
                or not np.allclose(mesh.domain_m, [e[-1] for e in edges], rtol=1e-10, atol=1e-12)):
            raise ExportError("invalid_mesh")
        dataset = ""
        piece = f'NumberOfPoints="{points}" NumberOfCells="{cells}"'
        centers = tuple((e[1:] + e[:-1]) * 0.5 for e in edges)
        data = pieces["PointData"] = [_Array("Normals", "Float64", points, 3, _vertices(mesh, normals=True))]
        pieces["Points"] = [_Array("Points", "Float64", points, 3, _vertices(mesh))]
        pieces["Cells"] = [
            _Array("connectivity", "Int64", 3 * cells, 1, _triangles(mesh)),
            _Array("offsets", "Int64", cells, 1,
                   (3 * np.arange(i + 1, min(i + CHUNK, cells) + 1, dtype="<i8") for i in range(0, cells, CHUNK))),
            _Array("types", "UInt8", cells, 1,
                   (np.full(min(CHUNK, cells - i), 5, dtype="u1") for i in range(0, cells, CHUNK))),
        ]
    else:
        cells = math.prod(len(e) - 1 for e in edges)
        points = math.prod(map(len, edges))
        coords = edges if dim == 3 else [*edges, np.array([0.0])]
        extent = " ".join(f"0 {len(e) - 1}" for e in coords)
        dataset = f' WholeExtent="{extent}"'
        piece = f'Extent="{extent}"'
        data = pieces["CellData"] = []
        if fmt == "vtr":
            pieces["Coordinates"] = [_Array(k, "Float64", len(e), 1, _chunks(e)) for k, e in zip("XYZ", coords)]
        else:
            origin = " ".join(str(float(e[0])) for e in coords)
            spacing = " ".join(str(_uniform(e) if len(e) > 1 else 1) for e in coords)
            dataset += f' Origin="{origin}" Spacing="{spacing}"'
    for name in fields:
        unit = units[name]
        count = points if surface else cells
        components = 3 if name in VECTORS else 1
        inventory.append(dict(name=name, components=components, tuples=count, unit=unit))
        chunks = (_samples(reader, name, unit, centers, mesh) if surface else _volume(reader, name, unit, dim))
        data.append(_Array(name, "Float64", count, components, chunks))
    raw = _provenance(source, reader, edges, inventory, mesh, options, study)
    meta = _Array("tm1_json", "UInt8", len(raw), 1, (raw,))
    arrays = [meta, *(a for group in pieces.values() for a in group)]
    compressed = compression == "zlib"
    kind = TYPES[fmt]

    def header():
        compressor = ' compressor="vtkZLibDataCompressor"' if compressed else ""
        parts = ['<?xml version="1.0"?>',
                 f'<VTKFile type="{kind}" version="1.0" byte_order="LittleEndian" header_type="UInt64"{compressor}>',
                 f'<{kind}{dataset}>', f"<FieldData>{meta.tag()}</FieldData>", f"<Piece {piece}>"]
        for key, group in pieces.items():
            attr = ' Normals="Normals"' if key == "PointData" else ""
            parts.extend((f"<{key}{attr}>", *(a.tag() for a in group), f"</{key}>"))
        parts.extend(("</Piece>", f"</{kind}>", '<AppendedData encoding="raw">_'))
        return "\n".join(parts).encode("ascii")

    start = header()
    end = b"\n</AppendedData>\n</VTKFile>\n"
    # zlib adds at most 23 bytes to each 32 KiB block.
    limit = len(start) + len(end) + sum(a.nbytes + (24 + 32 * math.ceil(a.nbytes / BLOCK) if compressed else 8)
                                        for a in arrays)
    if limit > MAX_BYTES or limit > budget:
        raise ExportError("too_large" if limit > MAX_BYTES else "disk_full")
    stream.write(start)
    for array in arrays:
        cancel()
        array.offset = stream.tell() - len(start)
        _write_array(stream, array, compressed, cancel)
    stream.write(end)
    stream.seek(0)
    stream.write(header())
    stream.seek(0, 2)
    if stream.tell() > min(MAX_BYTES, budget):
        raise ExportError("too_large")
    return dict(format=fmt, compression=compression, cells=cells, points=points, arrays=inventory,
                bytes=stream.tell(), result_id=reader.header.result_id)
