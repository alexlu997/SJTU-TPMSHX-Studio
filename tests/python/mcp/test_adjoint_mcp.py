"""Exercise ABI 2, the accepted prefix and offline handoff through the real stdio server."""

import ctypes
from dataclasses import replace
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from time import monotonic, sleep

import numpy as np
import pytest

from tests.python.optimization.test_adjoint_layer_b import sco2_case
from tm1.applications.ntop.bridge import verify_sealed_v2_bundle
from tm1.applications.optimization.adjoint_design import Settings
from tm1.applications.worker.study_protocol import ADJOINT_DEFAULTS, research_acknowledgment_sha256
from tm1.applications.worker.study_security import digest, file_info, read
from tm1.data_types.compute_config import ZoneInputConfig
from tm1.file_io.result_io import load_result
from .client import Client, uid
from .test_jobs import _reject_event_offset, archive
from .test_ntop import authorize

SAMPLE = dict(route="phase_v2", counts=[9, 5, 5], sampling="boundaries")
FORBIDDEN = {"result_id", "x", "controls_mm", "design", "diagnostics", "pick", "key", "row_sha256"}


def request(**settings):
    spec = Settings(grid=(6, 4, 3), shape=(3, 3, 3))
    cfg = replace(sco2_case(spec, fixed=True), zones=ZoneInputConfig()).to_dict()
    opts = dict(ADJOINT_DEFAULTS["adjoint"], branch_policy="one_sided", pressure_factor=[1.03, 1.03])
    return dict(
        request_id=uid(),
        profile="desktop_hx_v1",
        config=cfg,
        topology=spec.topology,
        kind="adjoint",
        field_spec=spec.spec,
        smoothness=spec.limits,
        adjoint=dict(opts, **settings),
    )


def invalid(c, name, **args):
    c.request("tools/call", dict(name="tm1_" + name, arguments=args), error=-32602)


def test_native_caps_closed_inputs_and_capacity(tmp_path):
    with Client(tmp_path / "root") as c:
        features = c.call("capabilities")
        caps = features["adjoint"]
        assert caps["interface_version"] == 2 and caps["enabled"] and not caps["requires_torch"]
        assert features["bo"] is all(find_spec(k) is not None for k in ("torch", "gpytorch", "botorch"))
        assert caps["dimensions"] == [3] and set(caps["fluids"]) == {"air", "water", "co2", "sco2"}
        assert "eos_h_TP" in caps["energy_models"] and "continuity_shift" in caps["preconditioners"]
        assert caps["paraview_export"] and features["paraview_export"] and caps["research_handoff"]
        assert "tm1_export_paraview" in features["tools"]
        assert (
            caps["limits"].items()
            >= dict(
                max_cells=3456,
                max_flow_dof_per_side=14000,
                max_total_dof=38000,
                decision_dim=1024,
                adjoint_max_evaluations=127,
            ).items()
        )
        args = request()
        for key, value in dict(
            search={},
            conditions=None,
            objective_mode="pareto_q_dp",
            mass_requirements=None,
            benchmark=True,
            output_dir="host",
            workers=2,
        ).items():
            invalid(c, "optimize_start", **dict(args, **{key: value}))
        invalid(c, "optimize_start", **dict(args, adjoint=dict(args["adjoint"], controlled_benchmark=True)))
        invalid(c, "optimize_start", **{k: v for k, v in args.items() if k != "smoothness"})
        for count in (32, 127):
            dry = c.call("optimize_start", dict(request(max_evaluations=count), dry_run=True))
            assert dry["solves_bound"] == dry["solves"] == 4 * count + 2
            assert dry["grid"] == [6, 4, 3] and dry["cells"] == 72
            assert dry["cell_solves_bound"] == dry["cell_solves"] == 72 * dry["solves"]
        large = request()
        large["config"]["solver"].update(Nx=32, Ny=16, Nz=8)
        for case in (
            large,
            request(max_evaluations=128),
            request(steps=21),
            dict(args, field_spec=dict(args["field_spec"], n_ctrl_z=4)),
        ):
            c.call("optimize_start", case, rejected="capacity")
        assert not list((c.root / "jobs").glob("*.json"))


def live_trace(c, job, minimum):
    end = monotonic() + 60
    while True:
        page = c.call("job_status", dict(job_id=job["job_id"], section="trace", limit=1))
        assert page["state"] in ("running", "accepted"), page
        if page["watermark"] >= minimum:
            assert page["progress"]["last_committed_seq"] == page["watermark"]
            assert page["progress"]["linear_residual"] <= 1e-10 and page["progress"]["stage"]
            return page
        assert monotonic() < end
        sleep(0.04)


def test_nonsmooth_job_preserves_physical_reason(tmp_path):
    with Client(tmp_path / "root") as c:
        args = request(initial_mm=[7., .5], branch_policy="reject", steps=1)
        args["field_spec"].update(L_bounds=[6., 8.], t_bounds=[.405, .6])
        failed = c.wait(c.call("optimize_start", args), state="failed")
        error = failed["error"]
        assert error["code"] == "nonsmooth" and "df_knot" in error["message_zh"]
        assert "严格拒绝" in error["message_zh"] and "单侧" in error["message_zh"]
        details = error["nonsmooth"]
        assert details["stage"] == "geometry" and details["affected_cells"] == 72
        assert details["node_distance_mm"] == 0 and details["jump"] > 0
        assert "output_sha256" not in failed


def test_native_minmod_reason_reaches_job_status(tmp_path):
    settings = Settings(grid=(12, 8, 8), shape=(4, 4, 4))
    config = replace(sco2_case(settings, fixed=True), zones=ZoneInputConfig())
    args = dict(request(), config=config.to_dict(),
                **{k: ADJOINT_DEFAULTS[k] for k in ("field_spec", "smoothness", "adjoint")})
    with Client(tmp_path / "root") as c:
        failed = c.wait(c.call("optimize_start", args), state="failed")
        error = failed["error"]
        assert error["code"] == "nonsmooth" and "enthalpy_minmod" in error["message_zh"]
        assert "B 侧" in error["message_zh"] and "活动裕量" in error["message_zh"] and "单侧" in error["message_zh"]
        info = error["nonsmooth"]
        assert info["side"] == "B" and info["stage"] == "enthalpy" and info["active_margin"] == 0
        assert abs(info["flux_kg_s"]) > info["roundoff_kg_s"] > 0


def test_cancel_active_adjoint(tmp_path):
    with Client(tmp_path / "root") as c:
        job = c.call("optimize_start", request())
        live_trace(c, job, 1)
        assert c.call("job_control", dict(job_id=job["job_id"], action="cancel"))["accepted"]
        stopped = c.wait(job, state="cancelled")
        assert "summary" not in stopped and "output_sha256" not in stopped
        assert not stopped["supported_actions"]


def test_trace_cursor_binds_the_initial_prefix(tmp_path):
    from types import SimpleNamespace
    from tm1.mcp.protocol import Rejected
    from tm1.mcp.tools import Tools
    from tm1.mcp.workspace import Workspace

    with Workspace(tmp_path / "root") as ws:
        service = Tools(ws, SimpleNamespace(mode="none"), {}, [])
        job = dict(job_id=uid(), request_id=uid(), state="running", frozen_sha256="1" * 64, trace=[1, 2, 3])
        ws.register(job)
        query = dict(section="trace", job_id=job["job_id"], limit=1)
        first = service._status(query)
        job["trace"].append(4)
        page = service._status(dict(query, cursor=first["next"], limit=10))
        assert page["trace"] == [2, 3] and page["watermark"] == 3 and "next" not in page
        assert service._status(query)["watermark"] == 4
        job["trace"][0] = -1
        with pytest.raises(Rejected, match="stale_cursor"):
            service._status(dict(query, cursor=first["next"]))
        job.update(state="completed", output_sha256="2" * 64)
        page = service._status(query)
        job.update(output_sha256="3" * 64)
        with pytest.raises(Rejected, match="stale_cursor"):
            service._status(dict(query, cursor=page["next"]))


def paused_study(c, params):
    job = c.call("optimize_start", params)
    assert c.call("optimize_start", params)["job_id"] == job["job_id"]
    first = live_trace(c, job, 2)
    assert first["trace"][0]["seq"] == 1 and "next" in first
    _reject_event_offset(c, first, "trace", job_id=job["job_id"])
    second = c.call("job_status", dict(request_id=job["request_id"], cursor=first["next"], limit=1))
    assert second["watermark"] == first["watermark"] and second["trace"][0]["seq"] == 2
    receipt = c.call("job_control", dict(job_id=job["job_id"], action="pause"))
    assert receipt["accepted"] and receipt["supported_actions"] == ["cancel"]
    paused = c.wait(job, state="paused")["summary"]
    assert paused["can_resume"] and not paused["official"] and "pareto" not in paused
    assert paused["states"]["recompute"] == "pending" and paused["budget"]["used_budget"] >= 2
    c.call("job_status", dict(job_id=job["job_id"], cursor=first["next"]), rejected="stale_cursor")
    return paused


def check_trace(c, done, paused):
    jid = done["study"]["job_id"]
    c.call("job_status", dict(job_id=jid, section="pareto"), rejected="unsupported")
    page = c.call("job_status", dict(job_id=jid, section="trace", limit=1))
    _reject_event_offset(c, page, "trace", job_id=jid)
    assert page["watermark"] == page["last_committed_seq"] == done["budget"]["accepted_steps"] + 1
    c.call(
        "job_status", dict(job_id=paused["study"]["job_id"], cursor=page["next"]), rejected="stale_cursor"
    )
    c.call("job_status", dict(job_id=jid, section="events", cursor=page["next"]), rejected="stale_cursor")
    rows = page["trace"]
    while "next" in page:
        page = c.call("job_status", dict(job_id=jid, cursor=page["next"], limit=1))
        rows.extend(page["trace"])
    assert len(rows) == page["watermark"] >= 3 and digest(rows) == done["trace_sha256"]
    for seq, row in enumerate(rows, 1):
        assert not FORBIDDEN.intersection(row) and row["source"] == "geometry_surrogate_v1"
        assert row["seq"] == seq and row["step"] == seq - 1 and row["feasible"]
        assert max(row["replay_defect"], row["linear_residual"]) <= 1e-10
    assert rows[paused["budget"]["accepted_steps"] + 1]["evaluation"] > paused["budget"]["used_budget"] + 1
    return rows


def read_vtr(c, receipt, result):
    from vtkmodules.vtkCommonCore import vtkVersion
    from vtkmodules.vtkIOXML import vtkXMLRectilinearGridReader
    from vtkmodules.util.numpy_support import vtk_to_numpy

    assert vtkVersion.GetVTKVersion() == "9.7.1"
    path = c.root / "exports" / receipt["artifact_id"] / "result.vtr"
    assert receipt["filename"] == path.name and list(path.parent.iterdir()) == [path]
    assert (
        path.stat().st_size == receipt["bytes"]
        and sha256(path.read_bytes()).hexdigest() == receipt["sha256"]
    )
    reader = vtkXMLRectilinearGridReader()
    reader.SetFileName(str(path))
    reader.Update()
    grid = reader.GetOutput()
    assert reader.GetErrorCode() == 0 and grid.GetNumberOfCells() == receipt["cells"]
    meta = json.loads(vtk_to_numpy(grid.GetFieldData().GetArray("tm1_json")).tobytes())
    assert c.root.name not in str(meta)
    for key in ("arrays", "role", "grid", "diagnostic_only", "result_id", "source_sha256", "limitation_zh"):
        assert meta.get(key) == receipt[key]
    assert meta["result_sha256"] == file_info(result)["sha256"]
    saved = load_result(result)
    assert meta["result_id"] == saved.result_id and tuple(grid.GetDimensions()) == tuple(
        n + 1 for n in receipt["grid"]
    )
    fields = dict(saved.fields) | dict(saved.metadata["design_fields"])
    for spec in receipt["arrays"]:
        name = spec["name"]
        data = vtk_to_numpy(grid.GetCellData().GetArray(name))
        if name.startswith("velocity"):
            expected = np.column_stack([fields[k + "c" + name[-1]].ravel(order="F") for k in "uvw"])
        else:
            expected = fields[name].ravel(order="F")
        np.testing.assert_array_equal(data, expected)


def check_official(c, done, cfg, rows):
    assert done["states"] == dict(
        recompute="passed",
        comparison="improved",
        physical="passed",
        design="rejected",
        qc="not_run",
        handoff="disabled",
    )
    assert (
        done["format"] == "optimization_adjoint_v1" and "pareto" not in done and done["selected_index"] == 1
    )
    assert done["certification"]["design"]["eligible"] is False
    official = done["official"]
    assert official["baseline"]["result_id"] != official["candidate"]["result_id"]
    assert official["candidate"]["metrics"]["Q_adv_A"] > official["baseline"]["metrics"]["Q_adv_A"]
    for index, role in enumerate(("baseline", "candidate")):
        row = official[role]
        design = row["design"]
        assert design["index"] == index and design["study"] == done["study"]
        assert (design["condition_id"], design["grid"], design["variant"]) == ("base", "coarse", "field")
        assert row["role"] == role and row["source"] == "official"
        assert row["source_step"] == (len(rows) - 1 if index else 0)
        for side in "AB":
            assert row["inlet_mass_kg_s"][side] == pytest.approx(
                cfg["fluid_" + side]["mass_flow_kg_s"], rel=1e-8
            )
        loaded = c.run("study_load_design", design=design, current_config=cfg)
        assert loaded["config_sha256"] == row["config_sha256"] == digest(loaded["config"])
        assert loaded["role"] == role and loaded["result_id"] == row["result_id"]
        assert loaded["certification"] == done["certification"]
        options = (
            dict(compression="zlib")
            if index
            else dict(format="vtr", compression="none", fields=["Ta", "Ts"])
        )
        receipt = c.run("export_paraview", source=dict(design=design), options=options)
        assert receipt["role"] == role and receipt["result_id"] == row["result_id"]
        assert receipt["diagnostic_only"] and receipt["limitation_zh"]
        assert len(receipt["arrays"]) == (11 if index else 2)
        read_vtr(
            c, receipt, c.root / "studies" / done["study"]["job_id"] / "official" / role / "results.h5"
        )
    for patch in (
        dict(index=2),
        dict(index=0),
        dict(row_sha256=digest(rows[1])),
        dict(grid="fine"),
        dict(variant="raw"),
        dict(condition_id="fake"),
    ):
        bad = dict(design, **patch)
        c.call(
            "study_load_design",
            dict(request_id=uid(), design=bad, current_config=cfg),
            rejected="stale_source",
        )
        c.call("export_paraview", dict(request_id=uid(), source=dict(design=bad)), rejected="stale_source")
    c.call(
        "fine_check",
        dict(request_id=uid(), study=done["study"], mode="auto", expected_revision=done["revision"]),
        rejected="unsupported",
    )
    c.call(
        "export_ntop_bundle",
        dict(
            request_id=uid(),
            source=dict(design=design),
            op="preview",
            route="csv_v1",
            sample=dict(counts=[5] * 3),
        ),
        rejected="unsupported",
    )
    c.call(
        "lattice_qc",
        dict(request_id=uid(), source=dict(design=official["baseline"]["design"]), sample=SAMPLE),
        rejected="unsupported",
    )
    return design


def handoff(c, design, approvals):
    parts = dict(source=dict(design=design), sample=SAMPLE)
    qc = c.run("lattice_qc", **parts)
    pre = c.run("export_ntop_bundle", **parts, op="preview", route="phase_v2")
    assert pre["states"]["handoff"] == "research_only" and pre["states"]["qc"] == "warn"
    assert pre["coverage"] == "full_voxel" and pre["plan_sha256"] == qc["plan_sha256"]
    assert pre["watermark"] == "research_unqualified" and pre["disclaimer_zh"]
    assert set(pre["design"]["reasons"]) == {"model_scope", "calibration_transfer", "speed_extrapolation"}
    assert not pre["design"]["eligible"] and not pre["design_by_role"]["candidate"]["eligible"]
    ack = pre["research_acknowledgment_sha256"]
    warning = pre["warning_sha256"]
    assert warning and ack == research_acknowledgment_sha256(pre["plan_sha256"]) and warning != ack
    write = dict(
        parts,
        op="write",
        route="phase_v2",
        plan_sha256=pre["plan_sha256"],
        request_id=uid(),
        research_handoff=True,
        research_acknowledgment_sha256=ack,
        confirmed_warning_sha256=warning,
    )
    invalid(c, "export_ntop_bundle", **{k: v for k, v in write.items() if k != "plan_sha256"})
    c.call("export_ntop_bundle", dict(write, research_handoff=False), rejected="research_ack_required")
    for k in ("research_handoff", "research_acknowledgment_sha256"):
        c.call(
            "export_ntop_bundle",
            {f: v for f, v in write.items() if f != k},
            rejected="research_ack_required",
        )
    for wrong in (warning, pre["plan_sha256"], "0" * 64):
        c.call(
            "export_ntop_bundle",
            dict(write, research_acknowledgment_sha256=wrong),
            rejected="research_ack_required",
        )
    c.call("export_ntop_bundle", dict(write, plan_sha256=ack), rejected="stale_source")
    c.call(
        "export_ntop_bundle", dict(write, confirmed_warning_sha256=ack), rejected="confirmation_required"
    )
    c.call(
        "export_ntop_bundle",
        {k: v for k, v in write.items() if k != "confirmed_warning_sha256"},
        rejected="confirmation_required",
    )
    c.call("export_ntop_bundle", write, rejected="approval_required")
    assert not list((c.root / "bundles").iterdir())
    authorize(c, approvals, "export_ntop_bundle", write, "research_handoff")
    c.call("export_ntop_bundle", dict(write, request_id=uid()), rejected="approval_required")
    exported = c.wait(c.call("export_ntop_bundle", write))["summary"]
    assert exported["watermark"] == pre["watermark"] and exported["states"] == pre["states"]
    folder = c.root / "bundles" / exported["bundle"]["job_id"]
    assert len(list(folder.iterdir())) == len(exported["files"]) == 14
    verify_sealed_v2_bundle(folder, expected_provenance_sha256=exported["provenance_sha256"])
    for name in ("ntop_mapping.json", "provenance.json"):
        doc = read(folder / name)
        assert doc["watermark"] == pre["watermark"] and doc["disclaimer_zh"] == pre["disclaimer_zh"]
        assert (
            doc["design"] == pre["design"]
            and doc["certification"]["design_by_role"] == pre["design_by_role"]
        )
        assert c.root.name not in str(doc)
    return exported["bundle"]


@pytest.mark.timeout(420)
def test_sco2_pause_resume_vtr_offline_and_denied_station(tmp_path):
    root = tmp_path / "private_workspace_sentinel"
    approvals = tmp_path / "private_consent_sentinel"
    approvals.mkdir()
    params = request()
    with Client(root, "--ntop-approval-mode", "file", "--ntop-approval-dir", str(approvals)) as c:
        c.sentinels.extend(
            [
                root.name.encode(),
                approvals.name.encode(),
                b"study_token",
                b"preview_token",
                b"_tm1_solver.pyd",
            ]
        )
        paused = paused_study(c, params)
        parent = root / "studies" / paused["study"]["job_id"]
        before = {f.relative_to(parent): file_info(f) for f in parent.rglob("*") if f.is_file()}
        done = c.run("optimize_resume", study=paused["study"])
        assert done["parent"] == paused["study"] != done["study"] and not done["can_resume"]
        assert done["curvature_reset"] and done["restart_count"] == 1
        assert done["budget"]["max_evaluations"] == paused["budget"]["max_evaluations"]
        assert before == {f.relative_to(parent): file_info(f) for f in parent.rglob("*") if f.is_file()}
        c.call("optimize_resume", dict(request_id=uid(), study=paused["study"]), rejected="stale_revision")
        rows = check_trace(c, done, paused)
        doc = read(root / "studies" / done["study"]["job_id"] / "optimization.json")
        assert doc["history"] == rows
        for side in "AB":
            assert doc["checkpoint"]["diagnostics"]["energy_relation_" + side] == "eos_h_TP"
        design = check_official(c, done, params["config"], rows)
        bundle = handoff(c, design, approvals)
    with Client(root, "--ntop-mode", "remote", "--ntop-origin", "https://offline.invalid") as c:
        for name, args in (
            ("ntop_check", dict(stage="phase_ntop", include_implicit=False)),
            ("ntop_build", dict(check_id=uid(), execution_sha256="0" * 64)),
        ):
            c.call(name, dict(request_id=uid(), bundle=bundle, **args), rejected="handoff_disabled")


@pytest.mark.parametrize("names", [("L_cell_mm", "t_wall_mm"), ("L", "t"), ("L", "t_wall_mm")])
def test_legacy_grid_simulation_and_vtr(tmp_path, names):
    from .test_jobs import cube

    cfg = cube()
    cell = dict(x0=0., x1=.65, y0=0., y1=.55)
    cell.update(zip(names, (7.25, .48), strict=True))
    cfg["zones"].update(enabled=True, axis="grid", grid=dict(cells=[cell]))
    with Client(tmp_path / "grid_run") as c:
        request = dict(request_id=uid(), config=cfg, profile="legacy")
        dry = c.call("simulate", dict(request, dry_run=True))
        assert dry["admissible"] and dry["cells"] == 60
        status = c.wait(c.call("simulate", request))
        ref = status["summary"]["run"]
        archive = c.root / "runs" / ref["job_id"] / "results.h5"
        result = load_result(archive)
        assert result.run_status["converged"] is True
        zones = result.metadata["parameters"]["zone_grid_cells"]
        assert zones[0]["L_m"] == pytest.approx(.00725) and zones[0]["t_m"] == pytest.approx(.00048)
        assert np.ptp(result.metadata["design_fields"]["L_field_m"]) > 0
        export = c.call("export_paraview", dict(request_id=uid(), source=dict(run=ref),
                                               options=dict(fields=["Ta", "Tb", "Ts"])))
        read_vtr(c, c.wait(export)["summary"], archive)


@pytest.mark.parametrize("key,alias", [("L", "L_cell_mm"), ("t", "t_wall_mm")])
def test_grid_aliases_must_agree(key, alias):
    cell = dict(x0=0., x1=.65, y0=0., y1=.55, L=7.25, t=.48, L_cell_mm=7.25, t_wall_mm=.48)
    cfg = ZoneInputConfig(enabled=True, axis="grid", grid=dict(cells=[cell]))
    assert cfg.validate().grid_cells()[0][key] == cell[key] and alias in cell
    cell[key] += .01
    with pytest.raises(ValueError, match=key + " conflicts with " + alias):
        cfg.validate()


@pytest.mark.parametrize("with_2d_vector", [False, True])
@pytest.mark.parametrize("present", [{"L_cell_mm": 7.25}, {"t_wall_mm": 0.48}, {}, {"L": 7.25, "t_wall_mm": 0.48}])
def test_legacy_grid_missing_dimension_rejected_at_preflight_and_submit(tmp_path, present, with_2d_vector):
    from .test_jobs import cube

    if not with_2d_vector and len(present) == 2:
        return
    cfg = cube()
    cell = dict(x0=0., x1=.65, y0=0., y1=.55, **present)
    zones = dict(enabled=True, axis="grid", grid=dict(cells=[cell]))
    if with_2d_vector:
        zones["pareto_x_decision"] = [v for pair in zip([5.5] * 18, [0.45] * 18) for v in pair]
    cfg["zones"] = zones
    with Client(tmp_path / "root") as c:
        c.call("simulate", dict(request_id=uid(), profile="legacy", config=cfg, dry_run=True), rejected="invalid")
        c.call("simulate", dict(request_id=uid(), profile="legacy", config=cfg), rejected="invalid")
        assert list((c.root / "jobs").glob("*.json")) == []


def test_paraview_run_and_closed_destination(tmp_path):
    with Client(tmp_path / "private_run_sentinel") as c:
        ref = archive(c)
        args = dict(request_id=uid(), source=dict(run=ref))
        for patch in (
            dict(path=str(tmp_path)),
            dict(output_dir=".."),
            dict(options=dict(filename="file.vtr")),
            dict(options=dict(compression="gzip")),
            dict(options=dict(fields=["Ta", "Ta"])),
            dict(options=dict(fields=["file"])),
            dict(options=dict(format="vtu")),
            dict(source=dict(config={})),
            dict(source=dict(run=ref, path="outside")),
        ):
            invalid(c, "export_paraview", **dict(args, **patch))
        assert not list((c.root / "exports").iterdir())
        job = c.call("export_paraview", dict(args, options=dict(fields=["Ta", "Tb", "Ts"])))
        status = c.wait(job)
        receipt = status["summary"]
        assert receipt["source"] == args["source"] and receipt["artifact_id"] == job["job_id"]
        assert status["artifacts"][-1]["sha256"] == receipt["sha256"]
        assert len({f["artifact_id"] for f in status["artifacts"]}) == 2
        folder = c.root / "runs" / ref["job_id"]
        read_vtr(c, receipt, folder / "results.h5")
        (folder / "metrics.json").write_bytes(b"{}")
        c.call("export_paraview", dict(args, request_id=uid()), rejected="stale_source")


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Check the native solver process handle.")
@pytest.mark.parametrize("abrupt", [False, True])
def test_adjoint_exit_seals_only_the_prefix(tmp_path, abrupt):
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    c = Client(tmp_path / "root")
    handle = None
    try:
        c.init()
        job = c.call("optimize_start", request(steps=10))
        jid = job["job_id"]
        first = live_trace(c, job, 1)
        pid = read(c.root / "jobs" / (jid + ".json"))["child_pid"]
        handle = api.OpenProcess(0x100000, False, pid)
        assert handle and api.WaitForSingleObject(handle, 0) == 258
        if abrupt:
            c.proc.kill()
            c.proc.wait(timeout=10)
        else:
            c.close()
        assert api.WaitForSingleObject(handle, 10000) == 0
        with Client(c.root) as restarted:
            status = restarted.call("job_status", dict(job_id=jid, section="trace"))
            assert status["state"] == "paused" and status["trace"][0] == first["trace"][0]
            assert status["summary"]["can_resume"] and not status["summary"]["official"]
            if abrupt:
                assert status["summary"]["reason"] == "interrupted"
            resume = dict(request_id=uid(), study=status["summary"]["study"], dry_run=True)
            assert restarted.call("optimize_resume", resume)["admissible"]
            trace = c.root / "studies" / jid / "trace"
            (trace / "checkpoint_0001.json").write_bytes(b"{}")
            restarted.call("optimize_resume", resume, rejected="stale_source")
    finally:
        if handle:
            api.CloseHandle(handle)
        if c.proc.poll() is None:
            c.close()
