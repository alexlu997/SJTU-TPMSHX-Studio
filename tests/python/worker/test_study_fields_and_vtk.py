"""Exercise the field and export RPCs through the desktop Worker."""

from hashlib import sha256
from importlib.util import find_spec
import json
import os
from uuid import uuid4

import pytest

from .client import HELLO
from .test_p2c_history_store import desktop_worker, _fast_2d_config
from .test_study import _listed, call, hx_base, optimization, quick, submit, view, wait


def _options(fmt):
    opts = dict(format=fmt, fields=["Ta", "Ts", "P_report_A", "vmag_B"], compression="none")
    if fmt == "vtu":
        opts.update(phase="S", detail="low")
    else:
        opts["fields"].extend(["velocity_A", "L_field_m", "t_field_m"])
    return opts


def _check(c, tmp, doc, origin="history"):
    path = tmp / f'export-{doc["request_id"]}.{doc["format"]}'
    assert set(doc) == {"request_id", "format", "compression", "arrays", "source_sha256", "sha256",
                        "cells", "points", "bytes", "result_id"}
    assert path.stat().st_size == doc["bytes"]
    assert sha256(path.read_bytes()).hexdigest() == doc["sha256"]
    assert len(doc["source_sha256"]) == 64
    assert str(tmp) not in json.dumps(doc)
    if find_spec("vtk") is not None:
        from tests.python.file_io.test_vtk_export import read_back

        obj, provenance, array = read_back(path)
        assert provenance["source"] == origin and provenance["source_sha256"] == doc["source_sha256"]
        assert provenance["result_id"] == doc["result_id"] and "study_token" not in provenance
        assert all(len(provenance[k + "_sha256"]) == 64 for k in ("config", "result", "metrics"))
        assert obj.GetNumberOfCells() == doc["cells"] and obj.GetNumberOfPoints() == doc["points"]
        if doc["format"] == "vtu":
            assert (array(obj.GetCellTypes()) == 5).all()
            assert provenance["sampling"] == "cell_center_trilinear_display"
        else:
            assert obj.GetCellData().GetArray("Ta").GetNumberOfTuples() == doc["cells"]
    assert not c.call("result.release_paraview", dict(request_id=str(uuid4())))["released"]
    assert path.exists()
    assert c.call("result.release_paraview", dict(request_id=doc["request_id"]))["released"]
    assert not path.exists()
    assert not c.call("result.release_paraview", dict(request_id=doc["request_id"]))["released"]


def _locked(c, pick):
    locked = wait(c, submit(c, dict(kind="load", pick=pick, base=hx_base())))["result"]["value"]
    assert locked["mode"] == "locked"
    assert ("thermal" in locked) == (pick["grid"] != "screening")
    return dict(study_token=locked["study_token"], pick=pick, config_sha256=locked["source"]["config_sha256"],
                expected_result_id=locked["result_id"])


def test_design_fields_and_exports(tmp_path):
    sid = f"{uuid4()}-1"
    tmp = tmp_path / "v1/tmp" / sid
    with desktop_worker(tmp_path, sid, hx=True) as (c, exchange):
        hello = c.call("protocol.hello", HELLO)
        assert hello["features"]["study_fields"] and call(c, "caps")["features"]["study_fields"]["enabled"]
        task = optimization("continuous")
        task["base"] = hx_base()
        task["search"]["n_init"] = 1
        task["smoothness"] = dict(kind="spline_gradient_v1", max_grad_L=0.05, max_grad_t=0.02)
        producer = wait(c, submit(c, task))
        key = view(c, producer)["rows"]["items"][0]["key"]
        pick = call(c, "detail", key=key)["choices"][0]["pick"]
        req = _locked(c, pick)
        assert call(c, "cached_quality", **req)["quality"] is None
        for group in (None, "pressure", "speed", "velocity_A", "velocity_B"):
            args = dict(group=group) if group else {}
            op = "export_field_group" if group else "export_field_block"
            doc = call(c, op, **req, **args)
            d = doc["descriptor"]
            assert doc["available"] and doc["source"] == "study" and doc["pick"] == pick
            assert doc["producer_job_id"] == producer["job"]["job_id"] == d["job_id"]
            assert doc["result_id"] == req["expected_result_id"] == d["result_id"]
            assert d["format"] == "tm1.field-block/" + ("1" if group else "0")
            assert all(len(doc[k + "_sha256"]) == 64 for k in ("result", "metrics", "pick", "config"))
            block, = exchange.rglob(d["resource_id"] + ".bin")
            assert block.stat().st_size == d["byte_length"] > 0
            assert c.call("result.release_block", dict(resource_id=d["resource_id"]))["released"]
            assert not block.exists()
        for patch in (dict(pick=dict(pick, condition_id="other")), dict(pick=dict(pick, variant="rounded")),
                      dict(study_token="0" * 64), dict(expected_result_id=str(uuid4())), dict(expected_result_id=None)):
            bad = dict(request=dict(req | patch, op="export_field_block", v=1))
            assert c.response(c.send("study.export_field_block", bad))["error"]["data"]["code"] == "study.stale_source"
        for fmt in ("vtr", "vtu"):
            reply = call(c, "export_paraview", **req, request_id=str(uuid4()), options=_options(fmt))
            _check(c, tmp, reply, "study")
        rid = str(uuid4())
        msg = dict(request=dict(req, op="export_paraview", v=1, request_id=rid, options=_options("vtu")))
        slow = c.send("study.export_paraview", msg)
        stop = c.send("result.cancel_paraview", dict(request_id=rid))
        assert c.response(stop)["result"]["cancelled"]
        assert c.response(slow)["error"]["data"]["code"] == "paraview.cancelled"
        assert not list(tmp.glob("export-*"))
        preview = dict(kind="preview", source=dict(kind="candidate", pick=pick),
                       sample=dict(route="phase_v2", counts=[2] * 3, sampling="boundaries", min_wall_mm=1.0))
        plan = wait(c, submit(c, preview))["result"]["value"]
        cached = call(c, "cached_quality", **req)["quality"]
        assert cached["qc"] == plan["qc"] and cached["phase_plan_sha256"] == plan["phase_plan_sha256"]
        assert cached["source_sha256"] == plan["stamp"]["source_sha256"]
        surface = {k: v for k, v in req.items() if k != "expected_result_id"}
        d = c.call("geometry.export_study_mesh", dict(surface, phase="S", detail="low"))
        assert d["phase_plan_sha256"] == cached["phase_plan_sha256"] and d["geometry_only"]
        assert d["byte_length"] == 24 * d["vertex_count"] + 12 * d["triangle_count"]
        assert "scalars" not in d["arrays"]
        assert c.call("result.release_block", dict(resource_id=d["resource_id"]))["released"]
        assert not list(exchange.rglob("*.bin"))


def test_screening_has_no_handle(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (c, _):
        snap = wait(c, submit(c, quick()))
        key = view(c, snap)["rows"]["items"][1]["key"]
        pick = call(c, "detail", key=key)["choices"][0]["pick"]
    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True) as (c, exchange):
        assert _listed(c)[snap["study_id"]]["integrity"] == "valid"
        req = _locked(c, pick)
        for op, extra in (("export_field_block", {}), ("export_field_group", {"group": "pressure"})):
            result = call(c, op, **req, **extra)
            assert not result["available"] and result["reason"] == "screening"
            assert result["result_id"] is result["descriptor"] is None
            assert not list(exchange.rglob("*.bin"))


def test_history_stage(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (c, _):
        cfg = _fast_2d_config()
        job = c.call("history.submit", dict(request_id=str(uuid4()), kind="full", config=cfg,
                                            source=dict(kind="file", label="legacy.json")))["job"]
        jid = job["job_id"]
        assert c.wait_state(jid, {"completed", "failed"})["state"] == "completed"
        row, = c.call("history.list", dict(visibility="visible"))["items"]
    sid = f"{uuid4()}-2"
    with desktop_worker(tmp_path, sid, hx=True) as (c, _):
        doc = c.call("history.open", dict(job_id=jid, row_version=row["row_version"]))
        args = dict(job_id=jid, expected_result_id=doc["result_id"], result_sha256=doc["result_sha256"],
                    metrics_sha256=doc["metrics_sha256"], request_id=str(uuid4()), options=_options("vtr"))
        method = "result.export_paraview"
        for patch in (dict(result_sha256="f" * 64), dict(options=dict(_options("vtr"), fields=["Ts", "Ts"])),
                      dict(path="never"), dict(options=_options("vtu"))):
            assert "error" in c.response(c.send(method, args | patch))
        _check(c, tmp_path / "v1/tmp" / sid, c.call(method, args))



def test_history_hx_volume_and_surface(tmp_path):
    cfg = hx_base()["config"]
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid, hx=True) as (c, _):
        current = c.call("case.normalize_config", dict(config=cfg))
        grid = c.call("case.preview_grid", dict(config=cfg))
        preflight = c.call("case.preflight", dict(config=cfg))
        params = dict(kind="full", config=cfg, resolved=cfg, request_id=str(uuid4()),
                      source=dict(kind="file", label="history.json"),
                      grid_summary=dict(actual_shape=grid["actual_shape"]),
                      physics=dict(revision=1, resources_sha256=current["resources_sha256"],
                                   evidence_sha256=preflight["calibration_evidence"]["overall"]["evidence_sha256"]))
        jid = c.call("history.submit", params)["job"]["job_id"]
        assert c.wait_state(jid, {"completed", "failed"})["state"] == "completed"
        row, = c.call("history.list", dict(visibility="visible"))["items"]
        doc = c.call("history.open", dict(job_id=jid, row_version=row["row_version"]))
        for fmt in ("vti", "vtu"):
            args = dict(job_id=jid, expected_result_id=doc["result_id"], result_sha256=doc["result_sha256"],
                        metrics_sha256=doc["metrics_sha256"], request_id=str(uuid4()),
                        options=dict(_options(fmt), compression="zlib"))
            _check(c, tmp_path / "v1/tmp" / sid, c.call("result.export_paraview", args))



def test_direct_quick_binds_grid_condition_and_producer(tmp_path):
    from tm1.applications.design import record
    from .test_desktop_hx_design import quick_case
    from .test_desktop_hx_matrix import cfg
    from .test_study import FIXTURES

    task = json.loads((FIXTURES / "quick_hx_request.json").read_text("utf-8"))["request"]["task"]
    case = record.case_row(quick_case())
    first = {k: case[k] for k in task["cases"][0]}
    task.update(mode="full_3d", evaluation="full_3d", template_config=cfg(3, "co2", "sco2", layout="XYZ").to_dict(),
                envelopes_m=[[0.06, 0.03, 0.03]], coarse_grid=[8, 6, 4], fine_grid=[12, 9, 6],
                k_s_W_mK=16., rho_s_kg_m3=7900., cases=[first, dict(first, case=2, T_in_hot_K=355.)])
    del task["nodes"]
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (c, exchange):
        snap = wait(c, submit(c, task))
        key = view(c, snap)["rows"]["items"][0]["key"]
        choices = call(c, "detail", key=key)["choices"]
        assert len(choices) == 4
        digests, results = set(), set()
        previous = None
        for choice in choices:
            pick = choice["pick"]
            req = _locked(c, pick)
            if previous:
                params = dict(request=dict(previous, op="export_field_block", v=1))
                assert c.response(c.send("study.export_field_block", params))["error"]["data"]["code"] == "study.stale_source"
            field = call(c, "export_field_block", **req)
            assert field["descriptor"]["cell_shape"] == task[pick["grid"] + "_grid"]
            group = call(c, "export_field_group", group="pressure", **req)
            assert field["producer_job_id"] == group["producer_job_id"] == snap["job"]["job_id"]
            assert field["result_id"] == group["result_id"] == req["expected_result_id"]
            for payload in (field, group):
                assert c.call("result.release_block", dict(resource_id=payload["descriptor"]["resource_id"]))["released"]
            digests.add(field["pick_sha256"])
            results.add(field["result_id"])
            previous = req
        assert len(results) == len(digests) == 4
        assert not list(exchange.rglob("*.bin"))



def test_late_study_descriptor_restores_shared_quota(tmp_path):
    from concurrent.futures import Future
    from types import SimpleNamespace

    import pytest

    from tm1.applications.protocol.framing import ProtocolError, decode_json
    from tm1.applications.worker.control import Read, Reads
    from tm1.applications.worker.field_exchange import FieldExchange
    from tm1.applications.worker.study_store import StudyRead

    exchange = FieldExchange(tmp_path / "exchange")
    frames = []
    service = SimpleNamespace(exchange=exchange, client=frames.append, studies=SimpleNamespace(locked=None))
    reads = Reads(service, SimpleNamespace(desktop_physics="hx-v1"))
    try:
        def reserve():
            return exchange.publish_binary(lambda stream: stream.truncate(64 << 20), 64 << 20)

        live, late = reserve(), reserve()
        assert exchange._reserved_bytes == 128 << 20
        with pytest.raises(ProtocolError) as busy:
            exchange.publish_binary(lambda stream: stream.write(b"x"), 1)
        assert busy.value.data["code"] == "block.busy"
        snapshot = SimpleNamespace(locked=object(), audit_requests=set())
        future = Future()
        future.set_result({"available": True, "descriptor": {"resource_id": late}})
        reads.running[future] = Read("late", "study.export_field_group",
                                     studies=SimpleNamespace(finish=StudyRead.finish.__get__(snapshot)))
        reads.finish(future)
        assert decode_json(frames.pop()[4:])["error"]["data"]["code"] == "study.stale_source"
        assert not exchange.release(late)["released"]
        assert exchange.release(live)["released"]
        assert exchange._reserved_bytes == 0 and not list(tmp_path.rglob("*.bin"))
    finally:
        reads.close()
        exchange.close()


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_paraview_release_io_failure_recovers_without_manual_old_id(tmp_path):
    cfg = hx_base()["config"]
    sid = f"{uuid4()}-1"
    tmp = tmp_path / "v1/tmp" / sid
    with desktop_worker(tmp_path, sid, hx=True) as (c, _exchange):
        current = c.call("case.normalize_config", dict(config=cfg))
        grid = c.call("case.preview_grid", dict(config=cfg))
        preflight = c.call("case.preflight", dict(config=cfg))
        params = dict(
            kind="full",
            config=cfg,
            resolved=cfg,
            request_id=str(uuid4()),
            source=dict(kind="file", label="history.json"),
            grid_summary=dict(actual_shape=grid["actual_shape"]),
            physics=dict(
                revision=1,
                resources_sha256=current["resources_sha256"],
                evidence_sha256=preflight["calibration_evidence"]["overall"]["evidence_sha256"],
            ),
        )
        jid = c.call("history.submit", params)["job"]["job_id"]
        assert c.wait_state(jid, {"completed", "failed"})["state"] == "completed"
        row, = c.call("history.list", dict(visibility="visible"))["items"]
        opened = c.call("history.open", dict(job_id=jid, row_version=row["row_version"]))
        base_req = dict(
            job_id=jid,
            expected_result_id=opened["result_id"],
            result_sha256=opened["result_sha256"],
            metrics_sha256=opened["metrics_sha256"],
            options=dict(format="vtr", fields=["Ta", "Ts"], compression="none"),
        )
        rid1 = str(uuid4())
        doc1 = c.call("result.export_paraview", dict(base_req, request_id=rid1))
        assert doc1["request_id"] == rid1
        staged1 = tmp / f"export-{rid1}.vtr"
        assert staged1.is_file()
        # While active and unreleased, a new export must be rejected with block.busy.
        busy = c.response(c.send("result.export_paraview", dict(base_req, request_id=str(uuid4()))))
        assert busy["error"]["data"]["code"] == "block.busy"
        # Hold a read handle so release_paraview fails with paraview.io.
        with staged1.open("rb"):
            failed_rel = c.response(c.send("result.release_paraview", dict(request_id=rid1)))
            assert failed_rel["error"]["data"]["code"] == "paraview.io"
            still_locked = c.response(c.send("result.export_paraview", dict(base_req, request_id=str(uuid4()))))
            assert still_locked["error"]["data"]["code"] == "paraview.io"
        # Once the transient lock clears, a brand new export succeeds without manually re-sending rid1.
        rid2 = str(uuid4())
        doc2 = c.call("result.export_paraview", dict(base_req, request_id=rid2))
        assert doc2["request_id"] == rid2 and not staged1.exists()
        staged2 = tmp / f"export-{rid2}.vtr"
        assert staged2.is_file()
        assert c.call("result.release_paraview", dict(request_id=rid2))["released"]
        assert not staged2.exists()
