"""Check desktop point order, physical windows and local evidence types."""

from pathlib import Path

import h5py
import pytest

from tm1.applications.design.verify_3d import _cross_spans
from tm1.applications.optimization import ntop_mapping as nt
from tm1.applications.optimization import phase_bundle
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.study_security import (
    check_hdf,
    check_paths,
    pinned_tree,
    read,
    relative,
)
from tests.python.worker.test_study import base, FIXTURES


@pytest.mark.parametrize("direction", range(6))
def test_six_directions(direction):
    cfg = base()["config"]
    g = cfg["geometry"]
    lengths = [g[key] for key in ("L_dom_m", "H_dom_m", "Lz_m")]
    for side, d in [("A", direction), ("B", direction ^ 1)]:
        a, b = _cross_spans(d, *lengths)
        cfg["bc_" + side].update(
            dir=d,
            in_ctr=0.3 * a,
            in_w=0.4 * a,
            out_ctr=0.7 * a,
            out_w=0.4 * a,
            in_z_ctr=0.5 * b,
            in_z_w=0.6 * b,
            out_z_ctr=0.5 * b,
            out_z_w=0.6 * b,
        )
    domain = [v * 1000 for v in lengths]
    ports = nt.ports(cfg, domain)
    assert len(ports) == 4 and all(not p["full_face"] for p in ports)
    axis = direction // 2
    assert ports[0]["flow"][axis] == (1 if direction % 2 == 0 else -1)
    assert ports[0]["ranges_mm"][axis][0] == pytest.approx(
        0 if direction % 2 == 0 else domain[axis]
    )
    for p in ports:
        assert sum(abs(x) for x in p["flow"]) == 1
        assert all(
            lo <= mid <= hi for (lo, hi), mid in zip(p["ranges_mm"], p["center_mm"])
        )
    ports[0]["role"] = "outlet"
    with pytest.raises(ProtocolError):
        nt.verify_ports(ports, domain)


def test_external_and_shared_evidence_is_rejected(tmp_path):
    path = tmp_path / "links.h5"
    with h5py.File(path, "x") as h5:
        h5["alias"] = h5py.ExternalLink("missing.h5", "/result")
    with pytest.raises(ProtocolError):
        check_hdf(path)
    for unsafe in (
        "../file",
        "./file",
        "/abs",
        "C:/abs",
        "file:stream",
        "folder./file",
        "name /file",
    ):
        with pytest.raises(ProtocolError):
            relative(unsafe)
    for key in (
        "directory",
        "case_file",
        "result_file",
        "record_file",
        "run_file",
        "checkpoint_file",
        "native_file",
    ):
        with pytest.raises(ProtocolError):
            check_paths([dict(nested={key: "../source"})])
    out = tmp_path / "out"
    out.mkdir()
    (out / "member").hardlink_to(path)
    with pytest.raises(ProtocolError):
        with pinned_tree(tmp_path, out):
            pytest.fail("A shared file passed the evidence check.")


def test_golden_contract():
    from tm1.applications.worker.study_protocol import validate_request

    samples = {f.stem: read(f) for f in FIXTURES.glob("*.json")}
    for name in ("quick", "parametric", "continuous"):
        validate_request("study.submit", samples[name + "_request"]["request"])
        view = samples[name + "_view"]["data"]
        assert view["input"] == samples[name + "_request"]["request"]["task"]
        assert all(r["key"]["ref"] == view["ref"] for r in view["rows"]["items"])
    assert not samples["caps_no_bo"]["data"]["features"]["bo"]["enabled"]
    assert samples["caps"]["data"]["features"]["bo"]["enabled"]
    assert samples["load"]["data"]["result"]["value"]["mode"] == "editable"
    assert samples["locked_load"]["data"]["result"]["value"]["mode"] == "locked"
    preview = samples["preview"]["data"]["result"]["value"]
    assert preview["preview_token"] == "1" * 64 and all(preview["checks"].values())
    receipt = samples["export_receipt"]["data"]["result"]["value"]
    assert [m["name"] for m in receipt["files"]] == list(nt.NAMES) and receipt[
        "reveal_token"
    ] is None
    assert all(not Path(f["name"]).is_absolute() for f in receipt["files"])


def _phase_source(tmp_path, *, dim=3, topology="Gyroid", varied=False, implicit=None, kind="quick"):
    from tm1.applications.design.record import FILE_NAME
    from tm1.applications.worker.study_security import digest

    cfg = base(dim)["config"]
    cfg["geometry"].update(tpms=topology, L_dom_m=0.007, H_dom_m=0.007, Lz_m=0.007 if dim == 3 else None)
    for side in "AB":
        bc = cfg["bc_" + side]
        for k in ("in", "out"):
            for m in ("", "_z") if dim == 3 else ("",):
                bc[k + m + "_ctr"] = 0.0035
                bc[k + m + "_w"] = 0.007
    sample = dict(route="phase_v2", counts=[2] * 3, sampling="boundaries")
    if dim == 2:
        sample["extrusion_depth_mm"] = 7.0
    if varied:
        cfg["zones"] = dict(
            enabled=True,
            axis="continuous",
            config=dict(
                spline_order=1,
                n_ctrl_x=2,
                n_ctrl_y=2,
                symmetric_y=False,
                x_decision=[7.0, 7.02, 7.01, 7.03, 0.56, 0.58, 0.58, 0.59],
            ),
        )
        sample["counts"] = [9, 9, 9]
    if implicit is not None:
        sample["implicit_counts"] = implicit
    source = tmp_path / "source"
    source.mkdir()
    candidate = dict(index=0)
    doc = {"format": "test." + kind, "rows" if kind == "quick" else "history": [candidate]}
    for path, data in (
        (source / (FILE_NAME if kind == "quick" else "optimization.json"), doc),
        (tmp_path / "view.json", dict(track="test", details=[dict(row=dict(mark=dict(check="pending")))])),
        (tmp_path / "accepted.json", dict(parent=None)),
    ):
        path.write_text(nt.compact(data), encoding="utf-8")
    pick = dict(key=dict(index=0, row_sha256=digest(candidate)), grid="coarse", variant="raw")
    task = dict(source=dict(pick=pick), sample=sample)
    return cfg, task, dict(original=dict(kind=kind), software={"version": "test"}), source, None, None


def _write_checked(obj, dest):
    from tm1.applications.optimization.export_ntop_csv import export_ntop

    return export_ntop(
        dict(desktop_plan=obj, output_dir=dest, confirmed_warning_sha256=obj.preview["warning_sha256"]), None
    )


@pytest.mark.parametrize("missing", [None, 0, 1])
def test_continuous_opening_indices_reach_the_preview(tmp_path, missing):
    args = _phase_source(tmp_path)
    if missing is not None:
        args[0]["bc_A"]["dir"] = missing
        prefix = "out" if missing else "in"
        for axis, width in (("", 0.0042), ("_z", 0.00006)):
            args[0]["bc_A"][prefix + axis + "_w"] = width
            args[0]["bc_A"][prefix + axis + "_ctr"] = width / 2
    obj = nt.plan(*args)
    qc = obj.preview["qc"]
    graph = qc["continuous_topology"]
    assert qc == obj.mapping["qc"]
    assert [v["port_index"] for v in graph["openings"]] == [i for i in range(4) if i != missing]
    assert obj.preview["export_allowed"] is (missing is None)
    if missing is None:
        graph["openings"][1]["port_index"] = 0
        assert not phase_bundle._certified(qc)


def test_full_box_evidence_seal_and_stream_cancel(tmp_path):
    from tm1.physical_models.tpms_phase import cancel_flag

    args = _phase_source(tmp_path)
    first = nt.plan(*args)
    second = nt.plan(*args, workers=2)
    assert first.preview["plan_sha256"] == second.preview["plan_sha256"]
    assert first.preview["warning_sha256"] == second.preview["warning_sha256"]
    assert first.mapping["qc"]["continuous_topology"]["certified"]
    assert any("裁切" in w for w in first.preview["warnings_zh"])
    stop = cancel_flag()
    stop.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        nt.write_package(first, tmp_path / "cancel", confirmed_warning_sha256=first.preview["warning_sha256"],
                         cancel=stop)
    assert not (tmp_path / "cancel").exists()
    first.mapping["qc"]["continuous_topology"]["leaf_counts"]["D_A"] += 1
    with pytest.raises(ProtocolError):
        _write_checked(first, tmp_path / "stale")
    assert not (tmp_path / "stale").exists()


class _Reader:
    """Parse the assignments on the card. Never import the production interpolator."""

    def __init__(self, folder):
        import ast
        import json
        import numpy as np

        self.np = np
        text = (folder / "ntop_formula_zh.md").read_text(encoding="utf-8")
        self.settings = json.loads(text.split("~~~json\n")[1].split("\n~~~")[0])
        self.maps = {}
        self.shape = tuple(self.settings["counts"])
        self.steps = self.settings["h_mm"]
        for name in ("tfield", *[f"phase_{i}" for i in "xyz"], *[f"grad_phase_{i}" for i in "xyz"]):
            table = np.loadtxt(folder / (name + ".csv"), delimiter=",")
            self.xyz = table[:, :3]
            self.maps[name] = name
            self.maps[name + "_data"] = table[:, 3:]

        def parse(block):
            assignments = []
            for line in block.split("~~~")[0].splitlines():
                if not line or line.startswith(("topology", "Sample(")):
                    continue
                lhs, expr = line.split(" = ")
                expr = expr.replace("^", "**").replace("1 mm", "1")
                assignments.append((lhs, ast.parse(expr, mode="eval").body))
            return assignments

        blocks = text.split("~~~text\n")
        self.interpolation = parse(blocks[1])
        self.iteration = parse(blocks[2])

    def _run(self, assignments, variables):
        import ast
        import operator

        np = self.np
        ops = {
            ast.Add: operator.add,
            ast.Mult: operator.mul,
            ast.Sub: operator.sub,
            ast.Div: operator.truediv,
            ast.Pow: operator.pow,
            ast.Lt: operator.lt,
            ast.Gt: operator.gt,
            ast.Eq: operator.eq,
        }

        def remap(name, pos):
            i, j, k = (np.rint(x / h).astype(int) for x, h in zip(pos, self.steps))
            rows = i + self.shape[0] * (j + self.shape[1] * k)
            data = self.maps[name + "_data"][rows]
            return data[:, 0] if data.shape[1] == 1 else data.T

        def sample(pos):
            block = self._run(self.interpolation, dict(self.maps, vx=pos[0], vy=pos[1], vz=pos[2]))
            if "q0" not in variables:
                self.initial = block
                for key in ("Gmax", "R", "epsG"):
                    variables[key] = block[key]
            return tuple(block[k] for k in ("q", "gx", "gy", "gz", "G", "T"))

        functions = dict(
            Abs=np.abs,
            Min=np.minimum,
            Max=np.maximum,
            Sqrt=np.sqrt,
            Sin=np.sin,
            Cos=np.cos,
            Floor=np.floor,
            If=np.where,
            Remap=remap,
            Sample=sample,
        )

        def read(expr):
            if isinstance(expr, ast.Name):
                return variables[expr.id]
            if isinstance(expr, ast.Constant):
                return expr.value
            if isinstance(expr, ast.Tuple):
                return tuple(read(x) for x in expr.elts)
            if isinstance(expr, ast.Call):
                return functions[expr.func.id](*(read(arg) for arg in expr.args))
            if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.USub):
                return -read(expr.operand)
            if isinstance(expr, ast.Compare):
                return ops[type(expr.ops[0])](read(expr.left), read(expr.comparators[0]))
            assert isinstance(expr, ast.BinOp)
            return ops[type(expr.op)](read(expr.left), read(expr.right))

        for lhs, expr in assignments:
            value = read(expr)
            if lhs.startswith("("):
                variables.update(zip(lhs[1:-1].split(","), value, strict=True))
            else:
                variables[lhs] = value
        return variables

    def evaluate(self, xyz):
        np = self.np
        result = self._run(self.iteration, dict(ux=xyz[:, 0], uy=xyz[:, 1], uz=xyz[:, 2]))
        P = np.stack([self.initial["P" + a] for a in "xyz"], axis=-1)
        J = np.stack([self.initial["J" + a + b] for a in "xyz" for b in "xyz"], axis=-1)
        return P, J.reshape(-1, 3, 3), result["Fsolid"]


@pytest.mark.parametrize("topology", ["Gyroid", "Diamond"])
def test_e01_independent_csv_and_card_reader(tmp_path, topology):
    import numpy as np

    args = _phase_source(tmp_path, topology=topology, varied=True, kind="continuous")
    obj = nt.plan(*args, workers=4)
    assert obj.preview["control_dimension"] == 2 and obj.preview["dimension"] == 3
    assert obj.preview["export_allowed"] and not obj.preview["implicit"]["requested"]
    dest = tmp_path / "map"
    with pytest.raises(ProtocolError):
        nt.write_package(obj, dest)
    assert not dest.exists()
    receipt = _write_checked(obj, dest)
    assert [i["name"] for i in receipt["files"]] == list(nt.V2_NAMES)
    other = nt.plan(*args, workers=1)
    assert other.preview["plan_sha256"] == obj.preview["plan_sha256"]
    assert nt.verify_package(other, dest, expected_files=receipt["files"]) == receipt["files"]
    with pytest.raises(ProtocolError):
        nt.verify_package(other, dest, expected_files=receipt["files"][:-1])
    assert "created_utc" not in obj.provenance
    assert (dest / "controls.csv").read_text(encoding="utf-8").splitlines()[1].split(",")[2] == "0"
    reader = _Reader(dest)
    rng = np.random.default_rng(72)
    points = [reader.xyz, rng.uniform(0.0, 7.0, (1000, 3))]
    for d in range(3):
        for side in (0.0, 7.0):
            face = rng.uniform(0.0, 7.0, (16, 3))
            face[:, d] = side
            points.append(face)
    points.append([r["xyz_mm"] for r in reader.settings["probes"]])
    xyz = np.vstack(points)
    P, J, F = reader.evaluate(xyz)
    expected = obj.phase.sample(xyz)
    np.testing.assert_allclose(P, expected["P"], atol=1e-10, rtol=0)
    np.testing.assert_allclose(J, expected["J"], atol=1e-9, rtol=0)
    np.testing.assert_allclose(F, expected["F"], atol=1e-6, rtol=0)


def test_e02_bytes_seal_and_member_mutation(tmp_path):
    import hashlib

    args = _phase_source(tmp_path)
    obj = nt.plan(*args)
    folder = tmp_path / "out"
    receipt = _write_checked(obj, folder)
    assert sum(i["bytes"] for i in receipt["files"]) == obj.preview["estimated_bytes"]
    for i, name in enumerate(nt.V2_NAMES):
        p = folder / name
        data = p.read_bytes()
        assert not data.startswith(b"\xef\xbb\xbf") and b"\r" not in data and data.endswith(b"\n")
        changes = [data[:-1], data.replace(b"\n", b"\r\n"), b"\xef\xbb\xbf" + data, b"X" + data[1:]]
        if i in (5, 8):
            changes.extend([(folder / nt.V2_NAMES[i + 1]).read_bytes(), data.replace(b"0,", b"-0,", 1)])
        if name.endswith("json"):
            changes.append(b'{"source":{},' + data[1:])
        for changed in changes:
            p.write_bytes(changed)
            with pytest.raises(ProtocolError):
                nt.verify_package(obj, folder)
        p.write_bytes(data)
    target = folder / "phase_x.csv"
    data = target.read_bytes().replace(b"6.283", b"8.283")
    target.write_bytes(data)
    for name in nt.NAMES[-2:]:
        doc = read(folder / name)
        doc["files"][5]["sha256"] = hashlib.sha256(data).hexdigest()
        (folder / name).write_bytes(phase_bundle._json_bytes(doc))
    with pytest.raises(ProtocolError):
        nt.verify_package(obj, folder)
    (folder / "unexpected").write_bytes(b"")
    with pytest.raises(ProtocolError):
        nt.verify_package(obj, folder)
    args[1]["source"]["pick"]["key"]["row_sha256"] = "f" * 64
    with pytest.raises(ProtocolError):
        nt.plan(*args)
    obj.mapping["wall"]["K"] = 8
    with pytest.raises(ProtocolError):
        _write_checked(obj, tmp_path / "stale")


def test_e01_extrusion_depth_and_co2(tmp_path):
    args = _phase_source(tmp_path, dim=2)
    cfg, task = args[:2]
    cfg["fluid_A"]["type"] = "co2"
    obj = nt.plan(*args)
    assert obj.mapping["tpms"]["threshold_value"] is None
    assert obj.mapping["dimension"] == 2 and obj.mapping["geometry_dimension"] == 3
    assert obj.mapping["depth_source"] == "user_extrusion"
    assert obj.phase.P[0, 0, -1, 2] > 6
    assert all(o["ranges_mm"][2] == [0.0, 7.0] for o in obj.mapping["ports"])
    cfg["geometry"]["Lz_m"] = 0.007
    with pytest.raises(ProtocolError):
        nt.plan(*args)
    cfg["geometry"]["Lz_m"] = None
    del task["sample"]["extrusion_depth_mm"]
    with pytest.raises(ProtocolError):
        nt.plan(*args)


def test_e03_implicit_readback_and_perforation(tmp_path):
    import numpy as np
    from tm1.postprocess.lattice_qc import ImplicitGrid, check_implicit

    args = _phase_source(tmp_path, implicit=[97] * 3)
    obj = nt.plan(*args, workers=4)
    verdict = obj.preview["implicit"]["qc"]
    assert verdict["state"] == "pass" and verdict["shifted_samples"] > 6_000_000
    assert verdict["max_surface_error_mm"] < 0.012
    folder = tmp_path / "map"
    receipt = _write_checked(obj, folder)
    assert [i["name"] for i in receipt["files"]] == list(nt.V2_IMPLICIT_NAMES)
    assert obj.preview["implicit"]["estimated_bytes"] == (folder / "tpms_implicit.csv").stat().st_size
    table = np.loadtxt(folder / "tpms_implicit.csv", delimiter=",")
    assert table.shape == (912673, 4)
    axes = tuple(np.unique(table[:, i]) for i in range(3))
    values = table[:, 3].reshape((97,) * 3, order="F")
    actual = check_implicit(obj.phase, ImplicitGrid(axes, values), obj.mapping["qc"], obj.mapping["ports"])
    assert actual["state"] == "pass"
    values[44:53, 44:53, 44:53] = 0.25
    damaged = check_implicit(obj.phase, ImplicitGrid(axes, values), obj.mapping["qc"], obj.mapping["ports"])
    assert damaged["state"] == "fail"


def test_e03_denied_optional_grid_and_budget(tmp_path, monkeypatch):
    args = _phase_source(tmp_path, implicit=[35, 36, 36])
    refused = nt.plan(*args)
    assert not refused.preview["export_allowed"] and refused.preview["preview_token"] is None
    with pytest.raises(ProtocolError):
        _write_checked(refused, tmp_path / "no")
    del args[1]["sample"]["implicit_counts"]
    monkeypatch.setattr(phase_bundle, "PACKAGE_LIMIT", 1024)
    limited = nt.plan(*args)
    assert not limited.preview["export_allowed"]
    with pytest.raises(ProtocolError):
        _write_checked(limited, tmp_path / "no")
    assert not (tmp_path / "no").exists()


def test_p04_and_e01_real_xy_control_archive_both_protocols(tmp_path):
    import os
    from tm1.compute import compute
    from tm1.data_types.compute_config import ComputeConfig
    from tm1.file_io.metrics_io import save_metrics
    from tm1.file_io.result_io import save_result
    from tm1.run_control.module_ports import RunControl

    cfg, task, *_ = _phase_source(tmp_path, varied=True)
    cfg["zones"]["config"].update(L_bounds=[4.0, 8.0], t_bounds=[0.3, 0.6])
    cfg["solver"].update(Nx=5, Ny=4, Nz=3)
    _, result, metrics = compute(
        ComputeConfig.from_dict(cfg), control=RunControl(native_library=os.getenv("TPMSHX_SOLVER_EXTENSION"))
    )
    save_result(result, tmp_path / "results.h5")
    save_metrics(metrics, tmp_path / "metrics.json")
    artifact = (None, tmp_path, result.case_id, result.result_id)
    accepted = dict(
        original={},
        software={},
        archive=dict(metrics_sha256=nt.file_info(tmp_path / "metrics.json")["sha256"]),
    )
    for version in (1, 2):
        sample = dict(counts=[9] * 3, sampling="boundaries", extrusion_depth_mm=None)
        if version == 2:
            sample["route"] = "phase_v2"
        doc = nt.plan(cfg, dict(source={"job_id": "run"}, sample=sample), accepted, None, artifact, None)
        assert doc.preview["stamp"]["integrity"] == "result_verified"
        dest = tmp_path / f"v{version}"
        receipt = nt.write_package(doc, dest, confirmed_warning_sha256=doc.preview.get("warning_sha256"))
        assert nt.verify_package(doc, dest) == receipt["files"]
        assert len(receipt["files"]) == version * 7
    cfg["zones"]["config"]["x_decision"][1] += 0.1
    with pytest.raises(ProtocolError):
        nt.plan(cfg, task, accepted, None, artifact, None)


@pytest.mark.parametrize(
    "kind,grid,variant",
    [("parametric", "fine", "raw"), ("parametric", "coarse", "rounded"), ("continuous", "fine", None)],
)
def test_e01_pick_evidence_and_file_links(tmp_path, kind, grid, variant):
    args = _phase_source(tmp_path, kind=kind)
    pick = args[1]["source"]["pick"]
    pick.update(grid=grid, variant=variant)
    obj = nt.plan(*args)
    assert obj.provenance["source"]["source"]["pick"] == pick
    folder = tmp_path / "map"
    _write_checked(obj, folder)
    (tmp_path / "alias.csv").hardlink_to(folder / "tfield.csv")
    with pytest.raises(ProtocolError):
        nt.verify_package(obj, folder)
