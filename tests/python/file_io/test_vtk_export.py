"""Read the streamed XML with an independent VTK reader."""

from dataclasses import replace
from hashlib import sha256
import json

import numpy as np
import pytest

from tests.python.worker.test_p2_field_group import _save_multifield_pair
from tm1.file_io.result_io import load_result, open_result_fields, save_result
from tm1.file_io.vtk_export import ExportError, write_vtk
from tm1.postprocess.lattice_mesh import LatticeMesh, trilinear_sample_cell_field


def read_back(path):
    vtk = pytest.importorskip("vtk")
    from vtk.util.numpy_support import vtk_to_numpy

    reader = dict(vti=vtk.vtkXMLImageDataReader, vtr=vtk.vtkXMLRectilinearGridReader,
                  vtu=vtk.vtkXMLUnstructuredGridReader)[path.suffix[1:]]()
    reader.SetFileName(str(path))
    reader.Update()
    assert reader.GetErrorCode() == 0
    obj = reader.GetOutput()
    raw = vtk_to_numpy(obj.GetFieldData().GetArray("tm1_json")).tobytes()
    assert b"SECRET" not in raw and b"Users" not in raw
    return obj, json.loads(raw), vtk_to_numpy


def _generate(folder, dim, uniform=False):
    path, _, fields = _save_multifield_pair(folder, dim=dim)
    if uniform:
        original = load_result(path)
        grid = dict(original.grid)
        for key in grid["axis_order"]:
            d = grid["d" + key]
            grid["d" + key] = np.full_like(d, 0.01)
            grid[key + "_edges"] = np.arange(len(d) + 1) * 0.01
        save_result(replace(original, grid=grid), path)
    return path, fields


def _write(path, target, compression, *, mesh=None, source="history", **options):
    with open_result_fields(path) as reader, target.open("w+b") as stream:
        provenance = dict(source=source, result_sha256=sha256(path.read_bytes()).hexdigest(),
                          path="C:/Users/SECRET", token="SECRET")
        info = write_vtk(stream, reader, dict(format=target.suffix[1:], compression=compression, **options),
                         provenance, mesh=mesh)
    assert info["bytes"] == target.stat().st_size
    return info


@pytest.mark.parametrize("dim", [2, 3])
@pytest.mark.parametrize("fmt,uniform", [("vtr", False), ("vtr", True), ("vti", True)])
@pytest.mark.parametrize("compression", ["none", "zlib"])
def test_volume(tmp_path, dim, fmt, uniform, compression):
    path, fields = _generate(tmp_path, dim, uniform)
    target = tmp_path / ("grid." + fmt)
    info = _write(path, target, compression)
    obj, data, array = read_back(target)
    assert data["dimension"] == dim and data["result_id"] == "r1" and data["arrays"] == info["arrays"]
    assert obj.GetExtent() == (0, 2, 0, 3, 0, 2 if dim == 3 else 0)
    assert obj.GetNumberOfCells() == info["cells"] == fields["Ta"].size
    assert obj.GetNumberOfPoints() == info["points"] == (36 if dim == 3 else 12)
    result = load_result(path)
    if fmt == "vtr":
        for name in "xyz":
            values = array(getattr(obj, "Get" + name.upper() + "Coordinates")())
            np.testing.assert_array_equal(values, result.grid.get(name + "_edges", [0]))
    else:
        np.testing.assert_allclose(obj.GetSpacing(), (0.01, 0.01, 0.01 if dim == 3 else 1))
    for spec in info["arrays"]:
        name = spec["name"]
        got = array(obj.GetCellData().GetArray(name))
        if name.startswith("velocity"):
            side = name[-1]
            want = np.column_stack([fields.get(c + "c" + side, np.zeros_like(fields["Ta"])).ravel(order="F")
                                    for c in "uvw"])
        elif name.startswith("vmag") and dim == 2:
            want = np.hypot(fields["uc" + name[-1]], fields["vc" + name[-1]]).ravel(order="F")
        else:
            want = (fields | dict(result.metadata["design_fields"]))[name].ravel(order="F")
        np.testing.assert_array_equal(got, want)


@pytest.mark.parametrize("source", ["history", "study"])
@pytest.mark.parametrize("compression", ["none", "zlib"])
def test_surface(tmp_path, source, compression):
    path, fields = _generate(tmp_path, 3)
    positions = np.array([[0, 0, 0], [.035, 0, 0], [.01, .015, .01]], dtype="<f4")
    mesh = LatticeMesh(positions, np.tile([0., -2., 3.] / np.sqrt(13.), (3, 1)),
                       np.array([[0, 1, 2]], dtype="u4"), (3, 3, 3), (.035, .045, .02), None, "S")
    target = tmp_path / "tri.vtu"
    info = _write(path, target, compression, source=source, mesh=mesh, phase="S", detail="low")
    obj, data, array = read_back(target)
    assert data["source"] == source and data["sampling"] == "cell_center_trilinear_display"
    assert obj.GetCellType(0) == 5 and obj.GetNumberOfCells() == 1
    np.testing.assert_array_equal(array(obj.GetCells().GetConnectivityArray()), [0, 1, 2])
    np.testing.assert_array_equal(array(obj.GetPoints().GetData()), positions)
    np.testing.assert_array_equal(array(obj.GetPointData().GetNormals()), mesh.normals)
    grid = load_result(path).grid
    edges = [grid[k + "_edges"] for k in "xyz"]
    centers = tuple((e[:-1] + e[1:]) / 2 for e in edges)
    for spec in info["arrays"]:
        name = spec["name"]
        np.testing.assert_array_equal(array(obj.GetPointData().GetArray(name)),
                                      trilinear_sample_cell_field(fields[name], centers, positions))


@pytest.mark.parametrize("dim", [2, 3])
def test_reject_nonuniform_or_missing_surface(tmp_path, dim):
    path, _ = _generate(tmp_path, dim)
    with pytest.raises(ExportError, match="nonuniform_grid"):
        _write(path, tmp_path / "no.vti", "none")
    with pytest.raises(ExportError, match="not_3d" if dim == 2 else "empty_phase"):
        _write(path, tmp_path / "no.vtu", "none")



def test_slab_order_and_exact_zlib_blocks(tmp_path, monkeypatch):
    from tm1.file_io import vtk_export

    path, fields = _generate(tmp_path, 3)
    names = ["ucA", "vcA", "wcA"]
    with open_result_fields(path) as reader:
        for limit in (1, 2, 5, 6, 12):
            slabs = list(reader.iter_cell_slabs(names, "m/s", limit=limit))
            for name, arrays in zip(names, zip(*slabs), strict=True):
                assert max(a.size for a in arrays) <= limit
                np.testing.assert_array_equal(np.concatenate(arrays), fields[name].ravel(order="F"))
    # A scalar has 96 bytes. A 32-byte zlib block forces a zero last size.
    monkeypatch.setattr(vtk_export, "BLOCK", 32)
    target = tmp_path / "blocks.vtr"
    _write(path, target, "zlib")
    obj, _, array = read_back(target)
    np.testing.assert_array_equal(array(obj.GetCellData().GetArray("Ta")), fields["Ta"].ravel(order="F"))


def test_reject_invalid_surface_and_budget(tmp_path):
    path, _ = _generate(tmp_path, 3)
    points = np.array([[0, 0, 0], [.02, 0, 0], [0, .02, 0]], dtype="f4")
    mesh = LatticeMesh(points, np.tile([0., 0., 1.], (3, 1)), np.array([[0, 1, 2]], dtype="u4"),
                       (3, 3, 3), (.035, .045, .02), None, "S")
    for bad in (replace(mesh, indices=mesh.indices[:, ::-1]), replace(mesh, indices=np.array([[0, 1, 1]])),
                replace(mesh, normals=mesh.normals * 0), replace(mesh, indices=np.array([[1, 2, 3]]))):
        with pytest.raises(ExportError, match="invalid_mesh"):
            _write(path, tmp_path / "invalid.vtu", "none", mesh=bad, phase="S", detail="low")
    with open_result_fields(path) as reader, (tmp_path / "small.vtr").open("w+b") as stream:
        with pytest.raises(ExportError, match="disk_full"):
            write_vtk(stream, reader, {"format": "vtr"}, {"source": "history"}, budget=100)
        assert not stream.tell()
