"""Exercise the field and export RPCs through the desktop Worker."""

from hashlib import sha256
from importlib.util import find_spec
import json
import os
from time import monotonic, sleep
from uuid import uuid4

import numpy as np
import pytest

from .client import HELLO
from .test_p2c_history_store import desktop_worker, _fast_2d_config, _wait_barrier, _worker_hook
from .test_study import _listed, call, hx_base, optimization, quick, rejected, submit, view, wait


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


def _locked(c, pick, base=None):
    locked = wait(c, submit(c, dict(kind="load", pick=pick, base=base or hx_base())))["result"]["value"]
    assert locked["mode"] == "locked"
    assert ("thermal" in locked) == (pick["grid"] != "screening")
    return dict(study_token=locked["study_token"], pick=pick, config_sha256=locked["source"]["config_sha256"],
                expected_result_id=locked["result_id"])


def _send(client, op, **args):
    return client.send("study." + op, dict(request=dict(v=1, op=op, **args)))


def _collect(client, pending):
    """Match concurrent replies by request ID, independent of completion order."""
    results = {}
    while pending:
        message = client.validate(client.read_frame())
        if "method" not in message:
            assert "result" in message, message
            results[pending.pop(message["id"])] = message["result"]
    return results


def _read_selections(client, exchange, selections, epoch):
    pending = {}
    for role, req in selections.items():
        for group in ("pressure", "speed", "velocity_A", "velocity_B"):
            pending[_send(client, "export_field_group", **req, group=group)] = role, group
        pending[_send(client, "export_field_block", **req)] = role, "temperature"
        pending[_send(client, "cached_quality", **req)] = role, "quality"
        mesh = {k: req[k] for k in ("study_token", "pick", "config_sha256")}
        mesh.update(phase="S", detail="low", view_id=role, generation=1, epoch=epoch)
        pending[client.send("geometry.export_study_mesh", mesh)] = role, "mesh"
    payloads = {}
    for (role, group), reply in _collect(client, pending).items():
        req = selections[role]
        assert reply["pick"] == req["pick"] and reply["config_sha256"] == req["config_sha256"]
        assert "study_token" not in reply and "locked.json" not in json.dumps(reply)
        if group == "mesh":
            assert reply["geometry_only"] and reply["study_result_id"] == req["expected_result_id"]
            desc = reply
        else:
            assert reply["result_id"] == req["expected_result_id"]
            if group == "quality":
                assert reply["quality"] is None
                continue
            desc = reply["descriptor"]
            assert desc["result_id"] == reply["result_id"] and desc["cell_shape"] == [6, 4, 4]
        rid = desc["resource_id"]
        block, = exchange.rglob(rid + ".bin")
        raw = block.read_bytes()
        assert len(raw) == desc["byte_length"] > 0
        payloads[role, group] = raw
        assert client.call("result.release_block", dict(resource_id=rid))["released"]
        assert not block.exists()
    assert not list(exchange.rglob("*.bin"))
    return payloads


_READ_BARRIERS = """
root = Path(__file__).parent
def watch_lock(event, args):
    if event in ('open', 'os.rename', 'os.link') and str(args[0 if event == 'open' else 1]).endswith('locked.json'):
        (root / 'saw-lock').touch()
sys.addaudithook(watch_lock)
if '--job-child' in sys.argv and (root / 'arm').exists():
    from tm1.applications.optimization.adjoint_study import Journal
    stage = Journal.stage
    def hold(self, event):
        stage(self, event)
        if event['stage'] == 'checkpoint':
            barrier()
    Journal.stage = hold
elif 'worker' in sys.argv:
    import threading
    from datetime import datetime, timedelta
    from tm1.applications.worker import study_store as store
    from tm1.applications.worker.field_exchange import FieldExchange
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=11 if (root / 'expire').exists() else 0)
    store.datetime = Clock
    publish = FieldExchange.publish_binary
    def expire_after_publish(self, *args, **kwargs):
        rid = publish(self, *args, **kwargs)
        if (root / 'expire-on-publish').exists():
            (root / 'expire').touch()
        return rid
    FieldExchange.publish_binary = expire_after_publish
    def occupy_reader():
        if (root / 'saturate').exists():
            (root / ('reader-' + threading.current_thread().name)).touch()
            deadline = time.monotonic() + 30
            while not (root / 'allow').exists():
                assert time.monotonic() < deadline
                time.sleep(.01)
    def pinned_read(event, args):
        if event == 'open' and threading.current_thread().name.startswith('archive-read'):
            path = Path(str(args[0]))
            if path.name == 'accepted.json' or path.parent.name == '_requests':
                occupy_reader()
    sys.addaudithook(pinned_read)
    def gate(fn):
        def run(self, *args, **kwargs):
            assert isinstance(self, store.StudyRead)
            assert threading.current_thread().name.startswith('archive-read')
            if fn.__name__ == 'open_design':
                occupy_reader()
            return fn(self, *args, **kwargs)
        return run
    store.StudyStore.open_design = gate(store.StudyStore.open_design)
    store.StudyStore.trace = gate(store.StudyStore.trace)
    issue = store.StudyStore._issue_read_ticket
    def issue_on_service(self, *args):
        assert threading.current_thread() is threading.main_thread()
        return issue(self, *args)
    store.StudyStore._issue_read_ticket = issue_on_service
"""


def _control_with_full_pool(client, hooks, job, picks):
    (hooks / "saturate").touch()
    pending = {_send(client, "open_design", pick=pick): role for role, pick in picks.items()}
    for i in range(22):
        pending[_send(client, "trace", job=job, after_seq=0, limit=1)] = i
    try:
        deadline = monotonic() + 15
        while len(list(hooks.glob("reader-*"))) < 4:
            assert monotonic() < deadline
            sleep(.01)
        busy = client.response(_send(client, "trace", job=job, after_seq=0, limit=1))
        assert busy["error"]["data"]["code"] == "block.busy"
        assert call(client, "status", job=job)["job"] == job
        assert call(client, "control", job=job, action="pause")["pause_requested"]
        assert call(client, "control", job=job, action="cancel")["cancel_requested"]
    finally:
        (hooks / "allow").touch()
    results = _collect(client, pending)
    assert all(results[i]["watermark"] == 1 for i in range(22))
    return results["candidate"]


def _official_vtr(client, stage, folder, role, req):
    from tm1.file_io.result_io import load_result
    from tm1.file_io.vtk_export import DESIGN, SCALARS, VECTORS

    fields = SCALARS | VECTORS | DESIGN
    compression = "none" if role == "baseline" else "zlib"
    options = dict(format="vtr", fields=list(fields), compression=compression)
    rid = str(uuid4())
    receipt = call(client, "export_paraview", **req, request_id=rid, options=options)
    path = stage / f"export-{rid}.vtr"
    saved = load_result(folder / "official" / role / "results.h5")
    assert receipt["bytes"] == path.stat().st_size and receipt["sha256"] == sha256(path.read_bytes()).hexdigest()
    assert receipt["role"] == role and receipt["result_id"] == req["expected_result_id"] == saved.result_id
    assert receipt["grid"] == [6, 4, 4] and receipt["diagnostic_only"] is True
    assert "仅限诊断" in receipt["limitation_zh"] and "study_token" not in json.dumps(receipt)
    assert {a["name"]: a["unit"] for a in receipt["arrays"]} == fields
    if find_spec("vtk") is not None:
        from tests.python.file_io.test_vtk_export import read_back

        obj, meta, array = read_back(path)
        assert obj.GetExtent() == (0, 6, 0, 4, 0, 4)
        assert obj.GetCellData().GetNumberOfArrays() == len(fields)
        for key in ("role", "result_id", "grid", "arrays", "diagnostic_only", "limitation_zh", "source_sha256"):
            assert meta[key] == receipt[key]
        assert meta["eligibility"] == "rejected" and meta["config_sha256"] == req["config_sha256"]
        for axis in "xyz":
            actual = array(getattr(obj, "Get" + axis.upper() + "Coordinates")())
            np.testing.assert_array_equal(actual, saved.grid[axis + "_edges"])
        for name in fields:
            if name in VECTORS:
                expected = np.column_stack([saved.fields[c + "c" + name[-1]].ravel(order="F") for c in "uvw"])
            else:
                source = saved.metadata["design_fields"] if name in DESIGN else saved.fields
                expected = source[name].ravel(order="F")
            np.testing.assert_array_equal(array(obj.GetCellData().GetArray(name)), expected)
    assert client.call("result.release_paraview", dict(request_id=rid))["released"]
    assert not path.exists()


def test_adjoint_parallel_reads_control_and_official_vtr(tmp_path):
    from .test_adjoint_study import _pick, _read_args, attempt, task

    sid = f"{uuid4()}-1"
    hooks = tmp_path / "hooks"
    original = task()
    with desktop_worker(tmp_path, sid, hx=True, env=_worker_hook(tmp_path, _READ_BARRIERS)) as (client, exchange):
        done = wait(client, submit(client, original))
        opened = view(client, done)
        picks = {role: _pick(client, opened, i) for i, role in enumerate(("baseline", "candidate"))}
        (hooks / "arm").touch()
        active = submit(client, task(steps=2))
        release = _wait_barrier(tmp_path)
        try:
            pending = {_send(client, "open_design", pick=pick): role for role, pick in picks.items()}
            pending[_send(client, "trace", ref=opened["ref"], after_seq=0, limit=64)] = "history"
            pending[_send(client, "trace", job=active["job"], after_seq=0, limit=64)] = "live"
            replies = _collect(client, pending)
            assert replies["history"]["watermark"] == opened["last_committed_seq"] == 2
            assert replies["live"]["watermark"] == 1
            reqs = {role: _read_args(replies[role]) for role in picks}
            payloads = _read_selections(client, exchange, reqs, 1)
            assert payloads["baseline", "mesh"] != payloads["candidate", "mesh"]
            bad = dict(reqs["candidate"], expected_result_id=replies["baseline"]["result_id"])
            assert rejected(client, "export_field_block", **bad) == "stale_source"
            assert rejected(client, "export_field_group", **bad, group="pressure") == "stale_source"
            wrong = dict(picks["candidate"], key=dict(picks["candidate"]["key"], index=2))
            assert rejected(client, "open_design", pick=wrong) == "stale_source"
            assert rejected(client, "export_paraview", **reqs["baseline"], request_id=str(uuid4()),
                            options=_options("vtr")) == "stale_source"
            assert call(client, "caps")["active"] == active["job"]
            latest = _control_with_full_pool(client, hooks, active["job"], picks)
        finally:
            release.touch()
        wait(client, active, "cancelled")
        for req in reqs.values():
            assert rejected(client, "cached_quality", **req) == "stale_source"
        assert call(client, "cached_quality", **_read_args(latest))["quality"] is None
        (hooks / "expire-on-publish").touch()
        assert rejected(client, "export_field_block", **_read_args(latest)) == "stale_source"
        assert (hooks / "expire").exists() and not list(exchange.rglob("*.bin"))
        assert rejected(client, "cached_quality", **_read_args(latest)) == "stale_source"
        (hooks / "expire-on-publish").unlink()
        (hooks / "expire").unlink()
        assert not list(tmp_path.rglob("locked.json")) and not (hooks / "saw-lock").exists()
        for role, pick in picks.items():
            req = _locked(client, pick, original["base"])
            locked = _read_selections(client, exchange, {role: req}, 2)
            assert locked == {key: raw for key, raw in payloads.items() if key[0] == role}
            _official_vtr(client, tmp_path / "v1/tmp" / sid, attempt(tmp_path, done) / "out", role, req)


def test_research_bundle_and_official_source_checks(tmp_path):
    from copy import deepcopy
    from dataclasses import replace
    from io import BytesIO

    from tm1.applications.ntop.bridge import verify_sealed_v2_bundle
    from tm1.applications.optimization import adjoint_study, phase_bundle as phase
    from tm1.applications.worker.study_api import resolve_design
    from tm1.applications.worker.study_protocol import research_acknowledgment_sha256
    from tm1.applications.worker.study_security import read
    from tm1.file_io.metrics_io import load_metrics
    from tm1.file_io.result_io import open_result_fields
    from tm1.file_io.vtk_export import ExportError, write_study_vtr
    from .test_adjoint_study import _pick, attempt, task

    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        done = wait(client, submit(client, task()))
        pick = _pick(client, view(client, done))
    folder = attempt(tmp_path, done)
    source = folder / "out"
    accepted = read(folder / "accepted.json")
    cfg, artifact, _ = resolve_design(source, accepted["original"], pick)
    report = read(source / "optimization.json")
    row = report["official"]["candidate"]
    stamp = phase.verify_result(cfg, phase.field(cfg), artifact)
    design = dict(role="candidate", pick=pick, config_sha256=phase.digest(cfg), study_result_id=row["result_id"],
                  verified=stamp, certification=report["certification"])
    metrics = load_metrics(artifact[1] / "metrics.json")
    options = dict(format="vtr", fields=["Ta"])
    stream = BytesIO()
    with open_result_fields(artifact[1] / "results.h5") as reader:
        for data, selection, official in (
            (report["history"][0], design, row),
            (reader, design, report["history"][0]),
            (reader, design, report["official"]["baseline"]),
            (reader, dict(design, verified=dict(stamp, integrity="screening_verified")), row),
            (reader, design, dict(row, source_step=0)),
        ):
            with pytest.raises(ExportError, match="invalid_source"):
                write_study_vtr(stream, data, options, design=selection, metrics=metrics, official=official)
            assert stream.getvalue() == b""

    request = dict(source=dict(kind="candidate", pick=pick),
                   sample=dict(route="phase_v2", counts=[9, 5, 5], sampling="boundaries"))
    plan = adjoint_study.phase_plan(cfg, request, accepted, source, artifact, None)
    target = tmp_path / "research"
    warning, ack = plan.preview["warning_sha256"], plan.preview["research_acknowledgment_sha256"]
    sha = plan.preview["plan_sha256"]
    assert len({warning, ack, sha}) == 3
    for handoff, consent, confirmed in ((False, None, warning), (True, None, warning), (False, ack, warning),
                                        (True, sha, warning), (True, warning, ack), (True, ack, sha)):
        with pytest.raises(phase.BundleError, match="research_ack_required|invalid"):
            phase.write_phase_bundle(plan, target, confirmed_warning_sha256=confirmed,
                                     research_handoff=handoff, research_acknowledgment_sha256=consent)
        assert not target.exists()
    # A warning-free QC fixture retains the real candidate's original rejection evidence.
    quiet = replace(plan, preview=deepcopy(plan.preview), mapping=deepcopy(plan.mapping),
                    provenance=deepcopy(plan.provenance))
    for doc in (quiet.preview, quiet.mapping, quiet.provenance):
        doc.pop("plan_sha256")
        doc["warnings_zh"] = []
        doc["states"]["qc"] = doc["certification"]["states"]["qc"] = "pass"
        if "qc" in doc:
            doc["qc"].update(state="pass", warnings=[])
    phase._seal(quiet, None)
    quiet_ack = research_acknowledgment_sha256(quiet.preview["plan_sha256"])
    quiet.preview["research_acknowledgment_sha256"] = quiet_ack
    assert quiet.preview["warning_sha256"] is None
    for handoff, consent in ((False, None), (True, None), (False, quiet_ack), (True, ack)):
        with pytest.raises(phase.BundleError, match="research_ack_required"):
            phase.write_phase_bundle(quiet, target, research_handoff=handoff, research_acknowledgment_sha256=consent)
        assert not target.exists()
    phase.write_phase_bundle(quiet, tmp_path / "quiet", research_handoff=True, research_acknowledgment_sha256=quiet_ack)
    receipt = phase.write_phase_bundle(plan, target, confirmed_warning_sha256=warning,
                                       research_handoff=True, research_acknowledgment_sha256=ack)
    assert receipt["watermark"] == "research_unqualified" and receipt["disclaimer_zh"]
    assert receipt["design"] == report["certification"]["design"] and receipt["design"]["eligible"] is False
    files = phase.verify_phase_bundle(target, plan=plan, expected_files=receipt["files"])
    assert len(files) == 14 and files[-1]["sha256"] == receipt["provenance_sha256"]
    verified = verify_sealed_v2_bundle(target, expected_provenance_sha256=receipt["provenance_sha256"])
    for name in ("mapping", "provenance"):
        assert verified[name]["watermark"] == receipt["watermark"]
        assert verified[name]["certification"]["design_by_role"] == report["certification"]["design_by_role"]
    for change in (dict(watermark=None), dict(disclaimer_zh=""), dict(research_acknowledgment_sha256="0" * 64)):
        with pytest.raises(phase.BundleError):
            phase.verify_phase_bundle(target, plan=replace(plan, preview=dict(plan.preview, **change)))

    # A new digest must not let a package replace the original reasons with a different verdict.
    altered = replace(plan, preview=deepcopy(plan.preview), mapping=deepcopy(plan.mapping),
                      provenance=deepcopy(plan.provenance))
    for doc in (altered.preview, altered.mapping, altered.provenance):
        doc.pop("plan_sha256")
        doc["design"]["reasons"] = ["changed"]
        doc["certification"]["design"]["reasons"] = ["changed"]
    phase._seal(altered, None)
    altered.preview["research_acknowledgment_sha256"] = research_acknowledgment_sha256(altered.preview["plan_sha256"])
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.write_phase_bundle(altered, tmp_path / "changed", confirmed_warning_sha256=altered.preview["warning_sha256"])
    assert not (tmp_path / "changed").exists()
    path = target / "provenance.json"
    path.write_bytes(path.read_bytes().replace(b"research_unqualified", b"research_unqualifieX"))
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.verify_phase_bundle(target, plan=plan, expected_files=files)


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



@pytest.mark.parametrize("invalid", ["generation", "revision", "expired", "encoding"])
def test_failed_open_never_evicts_a_live_ticket(invalid):
    from concurrent.futures import Future
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from tm1.applications.protocol.framing import decode_json
    from tm1.applications.worker.control import Read, Reads
    from tm1.applications.worker.study_protocol import reject
    from tm1.applications.worker.study_store import StudyRead

    issued, frames = [], []

    def manifest(sid, rev):
        assert (sid, rev) == ("study", 1)
        if invalid == "revision":
            reject("stale_revision")

    store = SimpleNamespace(sid="session", generation="current", manifest=manifest,
                            _issue_read_ticket=lambda *args: issued.append(args))
    service = SimpleNamespace(studies=store, client=frames.append)
    reads = Reads(service, SimpleNamespace(desktop_physics="hx-v1"))
    snapshot = StudyRead.__new__(StudyRead)
    snapshot.sid = store.sid
    snapshot.generation = "old" if invalid == "generation" else store.generation
    snapshot.audit_requests, snapshot.revisions, snapshot.used_ticket = set(), {"study": 1}, None
    ttl = -1 if invalid == "expired" else 60
    snapshot.pending_ticket = "new", dict(expires=datetime.now(timezone.utc) + timedelta(seconds=ttl))
    future = Future()
    future.set_result(dict(study_token=object() if invalid == "encoding" else "new"))
    reads.running[future] = Read("open", "study.open_design", studies=snapshot)
    try:
        reads.finish(future)
        code = decode_json(frames.pop()[4:])["error"]["data"]["code"]
        assert code == {"revision": "study.stale_revision", "encoding": "internal.error"}.get(invalid, "study.stale_source")
        assert not issued
    finally:
        reads.close()


@pytest.mark.parametrize("invalid", ["load", "revoked", "generation", "expired"])
def test_late_study_descriptor_restores_shared_quota(tmp_path, invalid):
    from concurrent.futures import Future
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    import pytest

    from tm1.applications.protocol.framing import ProtocolError, decode_json
    from tm1.applications.worker.control import Read, Reads
    from tm1.applications.worker.field_exchange import FieldExchange
    from tm1.applications.worker.study_store import StudyRead, StudyStore

    exchange = FieldExchange(tmp_path / "exchange")
    frames = []
    store = StudyStore.__new__(StudyStore)
    store.locked, store.sid, store.generation = None, "session", "current"
    entry = dict(session=store.sid, generation=store.generation, expires=datetime.now(timezone.utc) + timedelta(minutes=1))
    store.read_tickets = {"token": entry}
    service = SimpleNamespace(exchange=exchange, client=frames.append, studies=store)
    reads = Reads(service, SimpleNamespace(desktop_physics="hx-v1"))
    try:
        def reserve():
            return exchange.publish_binary(lambda stream: stream.truncate(64 << 20), 64 << 20)

        live, late = reserve(), reserve()
        assert exchange._reserved_bytes == 128 << 20
        with pytest.raises(ProtocolError) as busy:
            exchange.publish_binary(lambda stream: stream.write(b"x"), 1)
        assert busy.value.data["code"] == "block.busy"
        snapshot = SimpleNamespace(locked=object(), used_ticket=None if invalid == "load" else "token",
                                   audit_requests=set(), read_tickets=store.read_tickets.copy())
        if invalid == "revoked":
            assert store.release_read_ticket("token")
        elif invalid == "generation":
            store.generation = "next"
        elif invalid == "expired":
            entry["expires"] = datetime.now(timezone.utc)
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
