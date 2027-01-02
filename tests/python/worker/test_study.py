"""Exercise the desktop protocol through real worker and child pipes."""

import json
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4
import pytest

from tm1.applications.protocol.catalog import Catalog
from tm1.applications.protocol.framing import ProtocolError
from .client import HELLO, ROOT
from .test_p2c_history_store import desktop_worker

FIXTURES = Path(__file__).parent / "fixtures" / "study_v1"


def call(client, op, **args):
    return client.call("study." + op, dict(request=dict(v=1, op=op, **args)))


def submit(client, task):
    return call(client, "submit", request_id=str(uuid4()), task=task)


def wait(client, snap, state="completed"):
    deadline = monotonic() + 180
    while not snap["settled"] and snap["state"] != "publishing":
        sleep(0.08)
        snap = call(client, "status", job=snap["job"])
        assert monotonic() < deadline, snap
    assert snap["state"] == state, snap
    return snap


def view(client, snap):
    return call(
        client,
        "open",
        study_id=snap["study_id"],
        attempt_id=None,
        revision=snap["revision"],
        limit=100,
        cursor=None,
    )


def base(dim=3):
    from tm1.applications.worker.case_config import decode_desktop_config

    cfg = json.loads(
        (ROOT / f"examples/cases/air_{dim}d.json").read_text(encoding="utf-8")
    )
    return dict(config=decode_desktop_config(cfg)[0].to_dict(), revision=1)


def optimization(kind="parametric", method="sobol", mode="pareto_q_dp", dim=3):
    inputs = dict(
        kind=kind,
        base=base(dim),
        topology="Gyroid",
        conditions=None,
        search=dict(
            method=method, n_init=4, n_iter=int(method != "sobol"), q_batch=1, seed=43
        ),
    )
    limits = dict(dP_A_max_Pa=500000, dP_B_max_Pa=500000)
    if mode != "pareto_q_dp":
        limits["Q_min_W"] = 100
    req = dict(solid_density_kg_m3=7800, conditions=dict(current=limits))
    if kind == "parametric":
        space = dict(
            variables=["L_cell_mm", "t_wall_mm"],
            bounds=[[6.8, 7.2], [0.51, 0.59]],
            port_template=dict(kind="full_open"),
            arrangement="cross",
            min_cells_per_axis=3,
            min_port_width_m=0.005,
        )
        if mode == "min_volume":
            space.update(
                variables=["L_dom_m", "t_wall_mm"],
                bounds=[[0.059, 0.061], [0.51, 0.59]],
            )
        return dict(
            inputs,
            parametric_space=space,
            parametric_requirements=dict(
                req,
                objective_mode=mode,
                heat_aggregation="worst_ratio",
                material_label="steel",
            ),
        )
    field = dict(
        n_ctrl_x=2,
        n_ctrl_y=1,
        symmetric_y=False,
        spline_order=1,
        L_bounds=[6.8, 7.2],
        t_bounds=[0.51, 0.60],
    )
    if dim == 3:
        field["n_ctrl_z"] = 1
    return dict(
        inputs,
        field_spec=field,
        objective_mode=mode,
        mass_requirements=req if mode == "min_mass" else None,
    )


def quick():
    return json.loads((FIXTURES / "quick_request.json").read_text(encoding="utf-8"))[
        "request"
    ]["task"]


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_hx_quick_cross_checkout(tmp_path, monkeypatch, newline):
    from .test_desktop_hx_design import quick_case
    from .test_desktop_hx_matrix import control
    from tests.python.solver.test_desktop_hx_replay import resource_copy
    from tm1.applications.design import desktop_design, record
    from tm1.applications.design.sizing import size_fixed_cell
    from tm1.preprocess import desktop_hx

    source = resource_copy(tmp_path, monkeypatch, newline)
    case = quick_case()
    path = tmp_path / record.FILE_NAME
    with monkeypatch.context() as old:
        old.setattr(desktop_hx, "resources_sha256", lambda: source)
        design = size_fixed_cell([case], "Gyroid", 6.4, .46, df_mode="experimental", prop_model="mean", control=control())
        record.write(path, cases_file="inline", cases=[case], options=dict(df_mode="experimental"),
                     designs=[design], termination_reason="completed", elapsed_s=1., provenance={})
        task = json.loads((FIXTURES / "quick_hx_request.json").read_bytes())["request"]["task"]
        saved = record.case_row(case)
        task.update(resources_sha256=source, cases=[{k: saved[k] for k in task["cases"][0]}])
    resource_copy(tmp_path, monkeypatch, b"\r\n" if newline == b"\n" else b"\n")
    before = path.read_bytes()
    data = record.read(path)
    assert data["inputs"]["cases"][0]["resources_sha256"] == source
    pick = dict(key=dict(index=0), condition_id=str(case.case), grid="screening")
    resolved, _ = desktop_design.resolve(tmp_path, task, pick)
    assert resolved["flags"]["desktop_hx_v1"] and path.read_bytes() == before
    model = desktop_hx._RESOURCES / "model_parameters_v1.json"
    model.write_bytes(model.read_bytes().replace(b"8.314", b"8.315"))
    with pytest.raises(ValueError, match="different desktop HX resources"):
        record.read(path)
    with pytest.raises(ProtocolError):
        desktop_design._conditions(task)


def test_contract():
    plain = Catalog()
    desktop = Catalog(desktop_history=True)
    for name in ("job.submit", "optimization.load_design"):
        assert name in plain.operations and name not in desktop.operations
    assert (
        "study.submit" in desktop.operations and "study.submit" not in plain.operations
    )

    def validate(task):
        desktop.validate(
            "study.submit",
            "params",
            dict(request=dict(v=1, op="submit", request_id=str(uuid4()), task=task)),
        )

    validate(quick())
    for invalid in (
        dict(quick(), cpu_limit=2),
        dict(quick(), args_file="test"),
        dict(quick(), cases=[]),
        dict(quick(), cases=[dict(quick()["cases"][0], case=True)]),
        dict(optimization(), search=dict(optimization()["search"], seed=-1)),
    ):
        with pytest.raises(ProtocolError):
            validate(invalid)


def package(client, pick):
    src = dict(kind="candidate", pick=pick)
    task = dict(
        kind="preview",
        source=src,
        sample=dict(counts=[2, 3, 4], sampling="boundaries", extrusion_depth_mm=None),
    )
    preview = wait(client, submit(client, task))["result"]["value"]
    assert preview["point_count"] == 24 and len(preview["ports"]) == 4
    task = dict(
        kind="export",
        preview_token=preview["preview_token"],
        plan_sha256=preview["plan_sha256"],
    )
    snap = wait(client, submit(client, task), "publishing")
    assert not snap["settled"] and len(snap["staged"]["files"]) == 7
    ack = dict(
        v=1,
        job=snap["job"],
        outcome="aborted",
        plan_sha256=task["plan_sha256"],
        provenance_sha256=None,
    )
    assert client.call("study.publish_ack", dict(request=ack))["settled"]
    return preview


def test_real_quick(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        hello = client.call("protocol.hello", HELLO)
        assert "study.caps" in hello["operations"]
        caps = call(client, "caps")
        assert caps["features"]["quick"]["enabled"]
        assert not caps["adjoint"]["enabled"] and not caps["adjoint"]["readonly_design"]
        seed = wait(client, submit(client, dict(kind="seed", base=base())))["result"][
            "value"
        ]
        assert seed["mdot_hot_kg_s"] > 0 and seed["mdot_cold_kg_s"] > 0
        task = quick()
        first = submit(client, task)
        again = call(client, "submit", request_id=first["job"]["request_id"], task=task)
        assert again["job"] == first["job"]
        snap = wait(client, first)
        opened = view(client, snap)
        assert opened["counts"]["total"] == 4
        assert opened["input"] == task
        assert not list(tmp_path.rglob("history.json"))
        key = opened["rows"]["items"][1]["key"]
        pick = call(client, "detail", key=key)["choices"][0]["pick"]
        loaded = wait(
            client, submit(client, dict(kind="load", pick=pick, base=base()))
        )["result"]["value"]
        assert loaded["mode"] == "editable"
        from tm1.applications.worker.query import resolve_inlet_flow

        flow = resolve_inlet_flow(loaded["config"], True)
        for side, label in [("A", "hot"), ("B", "cold")]:
            assert flow["mass_flow_" + side + "_kg_s"] == pytest.approx(
                task["cases"][0]["mdot_" + label + "_kg_s"]
            )
        assert package(client, pick)["stamp"]["result_sha256"] is None
        verified = wait(
            client,
            submit(
                client,
                dict(
                    kind="quick_verify",
                    key=key,
                    coarse_grid=[8, 6, 4],
                    fine_grid=[16, 12, 8],
                ),
            ),
        )
        rows = view(client, verified)["rows"]["items"]
        d = call(client, "detail", key=rows[1]["key"])
        assert (
            d["choices"] and not call(client, "detail", key=rows[0]["key"])["choices"]
        )
        assert package(client, d["choices"][0]["pick"])["stamp"]["result_sha256"]
        current = call(
            client,
            "open",
            study_id=snap["study_id"],
            attempt_id=snap["attempt_id"],
            revision=verified["revision"],
            cursor=None,
            limit=2,
        )
        refreshed = call(client, "detail", key=current["rows"]["items"][1]["key"])[
            "choices"
        ][0]["pick"]
        selected = wait(
            client, submit(client, dict(kind="load", pick=refreshed, base=base()))
        )["result"]["value"]
        assert (
            client.call("history.list", dict(visibility="visible", limit=5))["total"]
            == 0
        )
        cfg = selected["config"]
        from tm1.applications.worker.case_config import decode_desktop_config

        assert decode_desktop_config(cfg)[0].to_dict() == cfg
        cfg["solver"].update(Nx=8, Ny=6, Nz=4)
        submission = dict(
            request_id=str(uuid4()),
            kind="full",
            config=cfg,
            resolved=cfg,
            source=selected["source"],
        )
        run = client.call("history.submit", submission)
        assert not client.call("history.submit", submission)["created"]
        assert run["number"] == 1
        jid = run["job"]["job_id"]
        assert client.wait_state(jid, {"completed", "failed"})["state"] == "completed"
        item = client.call("history.list", dict(visibility="visible", limit=5))[
            "items"
        ][0]
        opened = client.call(
            "history.open", dict(job_id=jid, row_version=item["row_version"])
        )
        assert (
            opened["source"]["kind"] == "study"
            and opened["source"]["label"] == "基于研究修改"
        )


@pytest.mark.parametrize("kind", ["parametric", "continuous"])
def test_real_sobol(tmp_path, kind):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        snap = wait(client, submit(client, optimization(kind)))
        opened = view(client, snap)
        assert opened["counts"]["usable"] == 4
        key = opened["rows"]["items"][0]["key"]
        dto = call(client, "detail", key=key)
        assert dto["choices"]
        pick = dto["choices"][0]["pick"]
        loaded = wait(
            client, submit(client, dict(kind="load", pick=pick, base=base()))
        )["result"]["value"]
        assert loaded["mode"] == ("editable" if kind == "parametric" else "locked")
        assert package(client, pick)["stamp"]["result_id"]
        fine = wait(
            client,
            submit(
                client,
                dict(
                    kind="fine",
                    key=key,
                    recommendation_revision=opened["recommendation_revision"],
                    fine_grid=[16, 12, 8],
                ),
            ),
        )
        opened = view(client, fine)
        assert opened["counts"]["checked"] == 1
        d = call(client, "detail", key=opened["rows"]["items"][0]["key"])
        assert any(c["pick"]["grid"] == "fine" for c in d["choices"])
        for choice in d["choices"]:
            if choice["pick"]["grid"] == "fine":
                assert package(client, choice["pick"])["stamp"]["result_id"]


@pytest.mark.bo
@pytest.mark.parametrize(
    ("method", "mode"), [("qlognehvi", "pareto_q_dp"), ("qlognei", "min_mass")]
)
def test_real_bo_restart(tmp_path, method, mode):
    pytest.importorskip("botorch")
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        assert call(client, "caps")["features"]["bo"]["enabled"]
        snap = submit(client, optimization("parametric", method, mode))
        call(client, "control", job=snap["job"], action="pause")
        pause = wait(client, snap, "paused")
        assert view(client, pause)["can_resume"]
    with desktop_worker(tmp_path, f"{uuid4()}-2") as (client, _):
        deadline = monotonic() + 30
        while (
            call(client, "list", cursor=None, limit=1)["items"][0]["integrity"]
            == "unchecked"
        ):
            assert monotonic() < deadline
            sleep(0.1)
        origin = view(client, pause)
        assert origin["can_resume"]
        complete = wait(client, submit(client, dict(kind="resume", ref=origin["ref"])))
        assert view(client, complete)["counts"]["total"] == 5
        native = (
            tmp_path
            / "v1"
            / "studies"
            / complete["study_id"]
            / "attempts"
            / complete["attempt_id"]
            / "out"
            / "optimization.json"
        )
        report = json.loads(native.read_text(encoding="utf-8"))
        assert report["method"] == method and len(report["proposals"]) == 1


@pytest.mark.parametrize(
    ("kind", "mode", "dim"),
    [
        ("parametric", "min_volume", 3),
        ("continuous", "min_mass", 3),
        ("continuous", "pareto_q_dp", 2),
    ],
)
def test_objective_modes(tmp_path, kind, mode, dim):
    task = optimization(kind, mode=mode, dim=dim)
    if dim == 2:
        task["base"]["config"]["geometry"]["Lz_m"] = 0.03
        task["field_spec"]["t_bounds"] = [0.35, 0.45]
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        snap = wait(client, submit(client, task))
        opened = view(client, snap)
        report = (
            tmp_path
            / "v1/studies"
            / snap["study_id"]
            / "attempts"
            / snap["attempt_id"]
            / "out/optimization.json"
        )
        native = json.loads(report.read_text(encoding="utf-8"))
        assert opened["counts"]["usable"] == native["n_usable"] > 0
        if native["n_evaluated"] < 4:
            assert native["stop_reason"] == "mass_lower_bound"
        assert opened["item"]["mode"] == mode
        if mode != "pareto_q_dp":
            assert opened["front_order"] == opened["verified_order"] == []
        if dim == 2:
            key = opened["rows"]["items"][0]["key"]
            pick = call(client, "detail", key=key)["choices"][0]["pick"]
            p = wait(
                client,
                submit(
                    client,
                    dict(
                        kind="preview",
                        source=dict(kind="candidate", pick=pick),
                        sample=dict(
                            counts=[2, 3, 1],
                            sampling="boundaries",
                            extrusion_depth_mm=None,
                        ),
                    ),
                ),
            )["result"]["value"]
            assert (
                p["dimension"] == 2
                and p["point_count"] == 6
                and p["ranges_mm"][2] == [0, 0]
            )


def rejected(client, op, **args):
    token = client.send("study." + op, dict(request=dict(v=1, op=op, **args)))
    data = client.response(token)["error"]["data"]
    return data["details"]["study"]["code"]


def assert_rejects_package_mutations(root, sid, snap):
    from tm1.applications.optimization import ntop_mapping as nt
    import shutil

    folder = root / "v1/tmp" / sid / snap["job"]["request_id"]
    a = json.loads((folder / "accepted.json").read_text(encoding="utf-8"))
    arc = a["archive"]
    run = root / "v1/runs" / arc["session_id"] / ("run-" + arc["request_id"])
    plan = nt.plan(
        arc["config"],
        a["preview"],
        a,
        None,
        (None, run, arc["case_id"], arc["result_id"]),
        None,
    )
    proof = json.loads((folder / "out/provenance.json").read_text(encoding="utf-8"))
    plan.provenance["created_utc"] = proof["created_utc"]
    assert nt.verify_package(plan, folder / "out") == snap["staged"]["files"]
    for i, name in enumerate(nt.NAMES):
        dest = root / f"mutation-{i}"
        shutil.copytree(folder / "out", dest)
        member = dest / name
        if i < 5:
            b = member.read_bytes()
            member.write_bytes(
                [
                    b"\xef\xbb\xbf" + b,
                    b"0,0,0,NaN\n" + b,
                    b[:-4],
                    b + b"1\n",
                    b.replace(b"inlet", b"outlet"),
                ][i]
            )
        else:
            doc = json.loads(member.read_text(encoding="utf-8"))
            doc["files"][0]["bytes"] = str(doc["files"][0]["bytes"])
            member.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(ProtocolError):
            nt.verify_package(plan, dest)


def test_run_archive_and_extrusion(tmp_path):
    from desktop.tests.ntop_package import verify
    from .test_p2c_history_store import _fast_2d_config

    cfg = _fast_2d_config()
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid) as (client, _):
        assert not call(client, "lookup", request_id=str(uuid4()))
        result = client.call(
            "history.submit",
            dict(
                request_id=str(uuid4()),
                kind="full",
                config=cfg,
                resolved=cfg,
                source=dict(kind="template", id="air-2d", label="空气 2D"),
            ),
        )
        jid = result["job"]["job_id"]
        assert (
            rejected(client, "submit", request_id=str(uuid4()), task=quick()) == "busy"
        )
        assert client.wait_state(jid, {"completed", "failed"})["state"] == "completed"
        row = client.call("history.list", dict(visibility="visible", limit=20))[
            "items"
        ][0]
        source = dict(job_id=jid, row_version=row["row_version"])
        opened = client.call("history.open", source)
        source.update(kind="run", result_id=opened["result_id"])
    sid = f"{uuid4()}-2"
    with desktop_worker(tmp_path, sid) as (client, _):
        task = dict(
            kind="preview",
            source=source,
            sample=dict(
                counts=[2, 3, 1], sampling="cell_centres", extrusion_depth_mm=None
            ),
        )
        bad = wait(client, submit(client, task), "failed")
        assert bad["error"]["code"] == "depth_required"
        task["sample"]["extrusion_depth_mm"] = 20
        preview = wait(client, submit(client, task))["result"]["value"]
        assert preview["depth_source"] == "user_extrusion"
        assert (
            preview["point_count"] == 6
            and preview["stamp"]["result_id"] == source["result_id"]
        )
        assert all(port["ranges_mm"][2] == [0, 20] for port in preview["ports"])
        task = dict(
            kind="export",
            plan_sha256=preview["plan_sha256"],
            preview_token=preview["preview_token"],
        )
        publishing = wait(client, submit(client, task), "publishing")
        verify(
            tmp_path / "v1" / "tmp" / sid / publishing["job"]["request_id"] / "out",
            preview,
            publishing["staged"],
        )
        assert_rejects_package_mutations(tmp_path, sid, publishing)
    with desktop_worker(tmp_path, f"{uuid4()}-3") as (client, _):
        assert call(client, "caps")["owner"] == "publishing"
        assert (
            rejected(client, "submit", request_id=str(uuid4()), task=quick()) == "busy"
        )
        ack = dict(
            v=1,
            job=publishing["job"],
            plan_sha256=preview["plan_sha256"],
            outcome="unknown",
            provenance_sha256=None,
        )
        snap = client.call("study.publish_ack", dict(request=ack))
        assert snap["error"]["code"] == "publish_unknown" and snap["settled"]
        assert client.call("study.publish_ack", dict(request=ack)) == snap
        assert (
            rejected(client, "submit", request_id=str(uuid4()), task=task)
            == "stale_source"
        )


def test_identity_and_integrity(tmp_path):
    rid = str(uuid4())
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        task = quick()
        first = call(client, "submit", request_id=rid, task=task)
        assert (
            rejected(client, "submit", request_id=rid, task=dict(task, refine=True))
            == "request_conflict"
        )
        assert (
            rejected(client, "status", job=dict(first["job"], job_id=str(uuid4())))
            == "not_found"
        )
        snap = wait(client, first)
        key = view(client, snap)["rows"]["items"][0]["key"]
        assert (
            rejected(client, "detail", key=dict(key, row_sha256="0" * 64))
            == "stale_source"
        )
        assert (
            rejected(
                client,
                "open",
                study_id=snap["study_id"],
                attempt_id=None,
                revision=1,
                limit=4,
                cursor=None,
            )
            == "stale_revision"
        )
        assert rejected(client, "list", limit=2, cursor="a" * 64) == "stale_revision"
        assert (
            rejected(client, "control", job=snap["job"], action="pause")
            == "action_unsupported"
        )
    folder = (
        tmp_path / "v1" / "studies" / snap["study_id"] / "attempts" / snap["attempt_id"]
    )
    output = next((folder / "out").glob("*.json"))
    output.write_bytes(output.read_bytes() + b" ")
    with desktop_worker(tmp_path, f"{uuid4()}-2") as (client, _):
        assert call(client, "lookup", request_id=rid)["job"] == first["job"]
        deadline = monotonic() + 20
        while (
            state := call(client, "list", limit=1, cursor=None)["items"][0]["integrity"]
        ) == "unchecked":
            assert monotonic() < deadline
            sleep(0.1)
        assert state == "invalid"
        assert rejected(client, "detail", key=key) == "evidence_invalid"


def test_duplicate_json_and_limits(tmp_path):
    import struct

    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        for value in ('1,"v":1', "NaN", "Infinity", "false", "2"):
            request = (
                '{"jsonrpc":"2.0","id":"x","method":"study.caps","params":{"request":{"op":"caps","v":'
                + value
                + "}}}"
            )
            payload = request.encode()
            client.process.stdin.write(struct.pack(">I", len(payload)) + payload)
            client.process.stdin.flush()
            frame = client.read_frame()
            assert (
                frame["id"] == "x" and frame["error"]["data"]["code"] == "study.invalid"
            )
        assert call(client, "caps")["owner"] == "idle"
    from tm1.applications.worker.study_protocol import validate_request

    task = dict(
        kind="preview",
        source=dict(kind="run", job_id=str(uuid4()), row_version=1, result_id="result"),
        sample=dict(
            counts=[100, 100, 100], sampling="boundaries", extrusion_depth_mm=None
        ),
    )
    q = dict(v=1, op="submit", request_id=str(uuid4()), task=task)
    validate_request("study.submit", q)
    for counts in ([1, 100, 1], [2, 3, True], [1000001, 1, 1], [2, 3, 4.5], [2, 3, 0]):
        task["sample"]["counts"] = counts
        with pytest.raises(ProtocolError):
            validate_request("study.submit", q)


def test_interrupted_registration_and_committed_head(tmp_path):
    from tm1.applications.worker.job_store import publish

    rid = str(uuid4())
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid) as (client, _):
        task = quick()
        task.pop("nodes")
        case = task["cases"][0]
        task.update(
            mode="fixed",
            cell=dict(topology="Gyroid", L_cell_mm=7, t_wall_mm=0.5),
            cases=[case, dict(case, case=case["case"] + 1, Q_W=None, dT_hot_K=10)],
        )
        snap = wait(client, call(client, "submit", request_id=rid, task=task))
        assert len(view(client, snap)["conditions"]) == 2
    studies = tmp_path / "v1/studies"
    ledger = studies / "_requests" / (rid + ".json")
    manifest = studies / snap["study_id"] / "manifest.json"

    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    original = read(ledger)
    m = read(manifest)
    # Replay a crash after commit and before the manifest CAS.
    publish(
        manifest,
        dict(
            m,
            state="submitted",
            revision=1,
            head=None,
            head_attempt_id=None,
            attempts=[],
        ),
    )
    prior = dict(original, state="submitted", settled=False, revision=1, result=None)
    publish(ledger, prior)
    absent = str(uuid4())
    job = dict(request_id=absent, job_id=str(uuid4()))
    publish(
        ledger.with_name(absent + ".json"),
        dict(prior, job=job, study_id=str(uuid4()), attempt_id=str(uuid4())),
    )
    with desktop_worker(tmp_path, f"{uuid4()}-2") as (client, _):
        assert call(client, "lookup", request_id=absent)["state"] == "interrupted"
        completed = call(client, "submit", request_id=rid, task=task)
        assert (
            completed["job"] == snap["job"]
            and completed["revision"] == 2
            and completed["state"] == "completed"
        )
        assert read(manifest)["head"] == m["head"]
        assert len(read(manifest)["attempts"]) == 1
        assert not list(tmp_path.glob("v1/runs/*-2/jobs/*/job.json"))


def test_forged_preview_and_cancel(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        assert (
            rejected(
                client,
                "submit",
                request_id=str(uuid4()),
                task=dict(kind="export", preview_token="0" * 64, plan_sha256="0" * 64),
            )
            == "stale_source"
        )
        task = quick()
        task["nodes"].update(
            L_cell_mm=list(range(4, 17)), t_wall_mm=[i / 10 for i in range(3, 10)]
        )
        snap = submit(client, task)
        assert (
            rejected(client, "control", job=snap["job"], action="pause")
            == "action_unsupported"
        )
        call(client, "control", job=snap["job"], action="cancel")
        result = wait(client, snap, "cancelled")
        assert result["settled"] and result["actions"] == []
        opened = view(client, result)
        assert opened["partial"] and not opened["can_resume"] and opened["ref"] is None
        assert call(client, "caps")["owner"] == "idle"


def test_rounding_pressure_flip(tmp_path):
    task = optimization()
    task["parametric_requirements"]["conditions"]["current"]["dP_B_max_Pa"] = 2900
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        first = view(client, wait(client, submit(client, task)))
        assert first["points"][0]["layers"]["rounded"] is None
        fine = dict(
            kind="fine",
            key=first["rows"]["items"][0]["key"],
            recommendation_revision=first["recommendation_revision"],
            fine_grid=[16, 12, 8],
        )
        opened = view(client, wait(client, submit(client, fine)))
        point = opened["points"][0]
        marks = point["layers"]
        assert (
            marks["raw"]["front"]
            and marks["raw"]["feasible"]
            and marks["raw"]["formal_eligible"]
        )
        assert not any(marks["rounded"].values())
        assert marks["fine"] is None and point["fine"] is None
        assert point["raw"]["x"] < 1 < point["rounded"]["x"]
        assert point["mark"]["check"] == "flipped"
        detail = call(client, "detail", key=point["key"])
        rounded = next(e for e in detail["metrics"] if e["variant"] == "rounded")
        pressure = next(
            m for m in rounded["metrics"] if m["key"] in ("dP_B", "dP_B_Pa")
        )
        assert pressure["limit"] == 2900 and pressure["unit"] == "Pa"
        assert pressure["residual"] == pytest.approx(point["rounded"]["x"] - 1)


def test_layer_marks_and_native_relative_residuals():
    from tm1.applications.optimization.study_view import layer_mark, metrics

    raw, rounded, fine = [
        layer_mark(
            dict(feasible=ok), dict(formal_eligible=False, exploration_eligible=ok)
        )
        for ok in (False, True, False)
    ]
    assert not raw["feasible"] and rounded["feasible"] and not fine["feasible"]
    assert rounded["exploration_eligible"] and not rounded["front"]
    assert layer_mark(None, None, front=True) is None
    values = dict(
        Q_W=338,
        dP_A_Pa=210,
        dP_B_Pa=100,
        residuals=dict(
            heat_shortfall=-2.37982355, pressure_excess_A=0.05, pressure_excess_B=0.0
        ),
    )
    limits = dict(Q_min_W=100, dP_A_max_Pa=200, dP_B_max_Pa=100)
    assert [m["residual"] for m in metrics(values, limits)] == [-2.37982355, 0.05, 0.0]
    assert metrics(dict(values, residuals={}), limits)[0]["residual"] is None
    assert metrics(dict(dP_B_Pa=0), limits)[0]["residual"] == -1
    missing = metrics(dict(dP_B_Pa=None), limits)[0]
    assert (
        missing["unit"] == "Pa"
        and missing["limit"] == 100
        and missing["residual"] is None
    )


def _listed(client):
    deadline = monotonic() + 30
    while True:
        items = call(client, "list", limit=20, cursor=None)["items"]
        if all(item["integrity"] != "unchecked" for item in items):
            return {item["study_id"]: item for item in items}
        assert monotonic() < deadline
        sleep(0.05)


def test_study_isolates_manifest_and_request_damage(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        good = wait(client, submit(client, optimization()))
        bad = wait(client, submit(client, quick()))
        studies = tmp_path / "v1/studies"
        folder = studies / bad["study_id"]
        manifest = folder / "manifest.json"
        original = manifest.read_bytes()
        m = json.loads(original)
        for patch in (
            dict(updated_utc=None),
            dict(updated_utc="2026-02-30T00:00:00Z"),
            dict(state="bad-state"),
            dict(label_zh={}),
            dict(mode="bad"),
            dict(integrity="broken"),
            dict(last_attempt_id=str(uuid4())),
            dict(head=dict(m["head"], evidence_sha256="0" * 64)),
            dict(attempts=[dict(m["attempts"][0], kind="fine")]),
        ):
            manifest.write_text(json.dumps(dict(m, **patch)), encoding="utf-8")
            page = _listed(client)
            assert page[good["study_id"]]["integrity"] == "valid"
            isolated = page[bad["study_id"]]
            assert isolated["integrity"] == "invalid" and isolated["diagnostic_zh"]
            assert isinstance(isolated["label_zh"], str)
        manifest.write_bytes(original)
        assert _listed(client)[bad["study_id"]]["integrity"] == "valid"
    ledger = studies / "_requests" / (bad["job"]["request_id"] + ".json")
    report = folder / "attempts" / bad["attempt_id"] / "out/quick_design.json"
    saved = ledger.read_bytes(), report.read_bytes()
    for i, (damage_ledger, damage_report) in enumerate(
        [(True, False), (False, True), (True, True)], 2
    ):
        ledger.write_bytes(b"{" if damage_ledger else saved[0])
        report.write_bytes(b"{" if damage_report else saved[1])
        with desktop_worker(tmp_path, f"{uuid4()}-{i}") as (client, _):
            page = _listed(client)
            assert page[bad["study_id"]]["integrity"] == "invalid"
            assert page[good["study_id"]]["integrity"] == "valid"
            assert (
                rejected(
                    client,
                    "open",
                    study_id=bad["study_id"],
                    attempt_id=None,
                    revision=bad["revision"],
                    cursor=None,
                    limit=5,
                )
                == "evidence_invalid"
            )
            assert view(client, good)["points"]
        assert ledger.read_bytes() == (b"{" if damage_ledger else saved[0])
        assert report.read_bytes() == (b"{" if damage_report else saved[1])


def test_old_attempt_audit_does_not_lock_valid_head(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        old = wait(client, submit(client, quick()))
        key = view(client, old)["rows"]["items"][1]["key"]
        check = dict(
            kind="quick_verify", key=key, coarse_grid=[8, 6, 4], fine_grid=[16, 12, 8]
        )
        current = wait(client, submit(client, check))
    ledger = tmp_path / "v1/studies/_requests" / (old["job"]["request_id"] + ".json")
    ledger.rename(ledger.with_suffix(".saved"))
    with desktop_worker(tmp_path, f"{uuid4()}-2") as (client, _):
        assert _listed(client)[old["study_id"]]["integrity"] == "valid"
        assert view(client, current)["ref"]["attempt_id"] == current["attempt_id"]
        # Wait for the single-threaded background audit queue to finish checking the older attempt.
        deadline = monotonic() + 30
        while True:
            code = rejected(
                client,
                "open",
                study_id=old["study_id"],
                attempt_id=old["attempt_id"],
                revision=current["revision"],
                cursor=None,
                limit=2,
            )
            if code != "not_ready":
                break
            assert monotonic() < deadline
            sleep(0.05)
        assert code == "evidence_invalid"


def test_unfinished_or_missing_audit_never_confers_integrity():
    from concurrent.futures import Future
    from tm1.applications.worker.study_store import StudyStore

    store = StudyStore.__new__(StudyStore)
    m = dict(study_id=str(uuid4()))
    key = (m["study_id"], str(uuid4()))
    store.audits = {}
    assert store.integrity(m, key[1]) == "unchecked"
    store.audits[key] = future = Future()
    assert store.integrity(m, key[1]) == "unchecked"
    future.set_exception(ValueError("damaged"))
    assert store.integrity(m, key[1]) == "invalid"


def test_partial_quick_projection_cannot_authorize_actions(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        task = quick()
        task["nodes"].update(
            L_cell_mm=[6 + 0.04 * i for i in range(16)],
            t_wall_mm=[0.4 + 0.005 * i for i in range(8)],
        )
        snap = submit(client, task)
        deadline = monotonic() + 40
        while ((snap.get("progress") or {}).get("n_evaluated") or 0) < 2:
            assert not snap["settled"] and monotonic() < deadline
            sleep(0.03)
            snap = call(client, "status", job=snap["job"])
        call(client, "control", job=snap["job"], action="cancel")
        result = wait(client, snap, "cancelled")
        q = dict(
            study_id=result["study_id"],
            attempt_id=result["attempt_id"],
            revision=result["revision"],
            limit=1,
            cursor=None,
        )
        opened = call(client, "open", **q)
        projection = opened["projection_ref"]
        assert opened["partial"] and opened["ref"] is None and not opened["can_resume"]
        key = opened["rows"]["items"][0]["key"]
        assert key["ref"] == projection and opened["rows"]["next_cursor"]
        q["cursor"] = opened["rows"]["next_cursor"]
        second = call(client, "open", **q)
        assert (
            second["projection_ref"] == projection
            and second["rows"]["items"][0]["key"] != key
        )
        detail = call(client, "detail", key=key)
        assert not detail["choices"] and not detail["verify"]["enabled"]
        pick = dict(key=key, condition_id="1", grid="screening", variant="screening")
        for action in (
            dict(kind="quick_verify", key=key, coarse_grid=None, fine_grid=None),
            dict(kind="load", pick=pick, base=base()),
            dict(
                kind="preview",
                source=dict(kind="candidate", pick=pick),
                sample=dict(
                    counts=[2, 3, 4], sampling="boundaries", extrusion_depth_mm=None
                ),
            ),
            dict(kind="resume", ref=projection),
        ):
            assert (
                rejected(client, "submit", task=action, request_id=str(uuid4()))
                == "not_ready"
            )
        q["revision"] -= 1
        assert rejected(client, "open", **q) == "stale_revision"
    with desktop_worker(tmp_path, f"{uuid4()}-2") as (client, _):
        assert _listed(client)[result["study_id"]]["integrity"] == "valid"
        assert view(client, result)["projection_ref"] == projection


def test_failed_successor_preserves_head_and_its_own_empty_projection(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        first = wait(client, submit(client, quick()))
        key = view(client, first)["rows"]["items"][1]["key"]
        # The fine grid does not refine the coarse grid.
        task = dict(
            kind="quick_verify", key=key, coarse_grid=[8, 6, 4], fine_grid=[8, 6, 4]
        )
        failed = wait(client, submit(client, task), "failed")
        head = view(client, failed)
        assert head["ref"]["attempt_id"] == first["attempt_id"]
        empty = call(
            client,
            "open",
            study_id=first["study_id"],
            attempt_id=failed["attempt_id"],
            revision=failed["revision"],
            limit=1,
            cursor=None,
        )
        assert empty["item"]["head"] == head["ref"]
        assert empty["projection_ref"]["attempt_id"] == failed["attempt_id"]
        assert empty["ref"] is None and empty["partial"] and not empty["rows"]["items"]
        assert rejected(client, "detail", key=key) == "stale_revision"


def test_projection_uses_independent_audited_layers(monkeypatch):
    from tm1.applications.optimization import pareto_io, study_view

    row = dict(index=0, directory="design_0000", status="completed", feasible=True)
    report = dict(
        format="optimization_parametric_v1",
        status="completed",
        history=[row],
        objective_mode="pareto_q_dp",
        parametric_requirements=dict(has_q_min=False),
        pareto_indices=[],
        n_usable=1,
        conditions=[],
    )
    monkeypatch.setattr(
        study_view,
        "read",
        lambda p, *args: report if p.name == "optimization.json" else {},
    )
    monkeypatch.setattr(study_view, "batch_conditions", lambda *args: ())

    def summary(ok):
        return dict(formal_eligible=False, exploration_eligible=ok)

    def obj(ok):
        return dict(feasible=ok, U=302, R=0.9 if ok else 1.1)

    coarse = dict(objectives=obj(False), stage_summary=summary(False))
    check = dict(
        rounding=dict(rounded_coarse_objectives=obj(True)),
        coarse_summary=summary(True),
        fine_objectives=obj(False),
        fine_summary=summary(False),
    )
    audit = dict(audited_coarse_evidence={0: coarse}, audited_fine_checks={0: check})
    rec = dict(
        recommendation_track="none",
        verification_coverage="complete",
        point_statuses={0: "flipped"},
    )
    monkeypatch.setattr(
        pareto_io, "audited_parametric_data", lambda *args: (audit, rec)
    )
    view = study_view.optimization_view(Path(), optimization(), "completed")
    point = view["points"][0]
    flags = point["layers"]
    for name, expected in (("raw", False), ("rounded", True), ("fine", False)):
        assert (
            flags[name]["feasible"] is flags[name]["exploration_eligible"] is expected
        )
        assert flags[name]["formal_eligible"] is False and not flags[name]["front"]
    assert not view["front_order"] and not view["verified_order"]


def test_study_security_relative_windows_reserved_fallback(monkeypatch):
    from tm1.applications.worker import study_security

    monkeypatch.setattr(study_security.os, "name", "nt")
    monkeypatch.delattr(study_security.os.path, "isreserved", raising=False)
    assert study_security.relative("optimization.json") == Path("optimization.json")
    assert study_security.relative("trials/0001/run.json") == Path("trials/0001/run.json")
    for bad in ("CON", "nul.txt", "sub/COM1", "sub/LPT\xb9.json", "CONIN$", "a<b", "a\x01b"):
        with pytest.raises(ProtocolError) as err:
            study_security.relative(bad)
        assert err.value.data["code"] == "study.path_denied"

@pytest.mark.bo
@pytest.mark.parametrize("method,q", [("qlognehvi", 1), ("qlognehvi", 2), ("qlognei", 1)])
def test_gradient_bo_restart(method, q, tmp_path):
    from tests.python.optimization.test_desktop_hx_continuous import exercise_search
    pytest.importorskip("botorch")
    import torch
    torch.set_num_threads(1)
    report = exercise_search(tmp_path, method, q)
    assert len(report["proposals"][0]["smoothness_checks"]) == q

def hx_base():
    from .test_desktop_hx_matrix import cfg

    c = cfg(layout="", delta=0.01).to_dict()
    c["geometry"].update(L_dom_m=0.007, H_dom_m=0.007, Lz_m=0.007, L_cell_mm=7.0, t_wall_mm=0.6)
    for side in "AB":
        bc = c["bc_" + side]
        for prefix in ("in", "out", "in_z", "out_z"):
            bc[prefix + "_ctr"] = 0.0035
            bc[prefix + "_w"] = 0.007
    return dict(config=c, revision=1)


@pytest.mark.parametrize("layout", ["XY", ""])
def test_hx_parametric_load_all_variants(tmp_path, layout):
    from .test_desktop_hx_matrix import cfg

    task = optimization("parametric")
    task["base"]["config"] = cfg(layout=layout).to_dict()
    task["search"]["n_init"] = 1
    task["parametric_space"].update(variables=["L_dom_m", "H_dom_m"],
                                    bounds=[[.05, .08], [.025, .05]], min_cells_per_axis=2)
    task["parametric_requirements"]["conditions"]["current"].update(dP_A_max_Pa=1e5, dP_B_max_Pa=1e5)
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        opened = view(client, wait(client, submit(client, task)))
        key = opened["rows"]["items"][0]["key"]
        fine = dict(kind="fine", key=key, recommendation_revision=opened["recommendation_revision"],
                    fine_grid=[12, 9, 6])
        checked = view(client, wait(client, submit(client, fine)))
        detail = call(client, "detail", key=checked["rows"]["items"][0]["key"])
        picks = [choice["pick"] for choice in detail["choices"]]
        assert {(pick["grid"], pick["variant"]) for pick in picks} == {
            ("coarse", "raw"), ("coarse", "rounded"), ("fine", "rounded")}
        for pick in picks:
            load = dict(kind="load", pick=pick, base=task["base"])
            value = wait(client, submit(client, load))["result"]["value"]
            assert value["mode"] == ("locked" if layout else "editable")
            assert value["source"]["pick"] == pick
            if layout:
                assert value["result_id"] and value["thermal"]["result_sha256"]
            else:
                assert not value["config"]["zones"]["enabled"]


def test_hx_quick(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        caps = call(client, "caps")
        assert caps["defaults"]["quick_fluids"] == ["air", "water", "sco2", "co2"]
        golden = json.loads((FIXTURES / "caps_no_bo.json").read_bytes())
        assert caps["ntop_build_v1"] == golden["data"]["ntop_build_v1"]
        assert caps["limits"]["token_ttl_s"] == 600 and caps["limits"]["max_qc_voxels"] == 64_000_000
        for k in ("desktop_hx_v1", "phase_v2", "study_mesh", "spline_gradient_v1", "phase_qc", "implicit"):
            assert caps["features"][k]["enabled"]
        task = quick()
        assert rejected(client, "submit", task=task, request_id=str(uuid4())) == "invalid"
        task.update({k: caps["defaults"][k] for k in ("desktop_hx_v1", "parameter_version", "resources_sha256")})
        assert task == json.loads((FIXTURES / "quick_hx_request.json").read_text("utf-8"))["request"]["task"]
        opened = view(client, wait(client, submit(client, task)))
        row = opened["rows"]["items"][0]
        assert row["calibration"]
        assert not opened["item"]["read_only"] and "desktop_hx_v1" in opened["physics_label"]
        assert "stayed_smooth" not in json.dumps(opened)
        detail = call(client, "detail", key=row["key"])
        assert "calibration_evidence" in json.dumps(detail)


def test_hx_locked_phase_publication(tmp_path):
    from tm1.applications.optimization.ntop_mapping import V2_NAMES, V2_IMPLICIT_NAMES

    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        task = optimization("continuous")
        task["base"] = hx_base()
        task["search"]["n_init"] = 1
        task["smoothness"] = dict(kind="spline_gradient_v1", max_grad_L=0.05, max_grad_t=0.02)
        assert task == json.loads((FIXTURES / "continuous_hx_request.json").read_text("utf-8"))["request"]["task"]
        opened = view(client, wait(client, submit(client, task)))
        key = opened["rows"]["items"][0]["key"]
        detail = call(client, "detail", key=key)
        assert "calibration_evidence" in json.dumps(detail)
        assert opened["smoothness"] == task["smoothness"] and opened["proposal_policy"] == "gradient_feasible_v1"
        assert detail["physics_label"] == opened["physics_label"] and detail["smoothness_checks"]["L"]["feasible"]
        pick = detail["choices"][0]["pick"]
        ticket = call(client, "open_design", pick=pick)
        assert not list(tmp_path.rglob("locked.json"))
        assert call(client, "cached_quality", pick=pick, config_sha256=ticket["config_sha256"],
                    study_token=ticket["study_token"], expected_result_id=ticket["result_id"])["quality"] is None
        load = dict(kind="load", pick=pick, base=task["base"])
        locked = wait(client, submit(client, load))["result"]["value"]
        assert locked["study_token"] != ticket["study_token"]
        assert locked["geometry_only"] and locked["mode"] == "locked"
        params = dict(study_token=locked["study_token"], pick=pick,
                      config_sha256=locked["source"]["config_sha256"], phase="S", detail="low")
        method = "geometry.export_study_mesh"
        for bad in (dict(study_token="0" * 64), dict(config_sha256="0" * 64)):
            assert "error" in client.response(client.send(method, dict(params, **bad)))
        mesh = client.call(method, params)
        assert mesh["format"] == "tm1.surface-mesh/1" and mesh["source"] == "study"
        assert mesh["delta"] == 0.01 and mesh["wall_rule"] == "normal_offset_v2"
        assert "scalars" not in mesh["arrays"] and mesh["geometry_only"]
        assert client.call("result.release_block", dict(resource_id=mesh["resource_id"]))["released"]
        sample = dict(route="phase_v2", counts=[2] * 3, sampling="boundaries")
        src = dict(kind="candidate", pick=pick)
        preview = dict(kind="preview", source=src, sample=sample)
        pending = submit(client, preview)
        assert "cancel" in pending["actions"]
        wait(client, call(client, "control", job=pending["job"], action="cancel"), "cancelled")
        blocked = wait(client, submit(client, dict(preview, sample=dict(sample, min_wall_mm=1.0))))["result"]["value"]
        assert not blocked["export_allowed"] and blocked["preview_token"] is None
        for implicit, names in ((False, V2_NAMES), (True, V2_IMPLICIT_NAMES)):
            if implicit:
                sample.update(implicit_counts=[97] * 3)
            p = wait(client, submit(client, preview))["result"]["value"]
            assert p["export_allowed"] and p["qc"]["export_allowed"], p
            assert p["phase_plan_sha256"] == mesh["phase_plan_sha256"]
            export = dict(kind="export", preview_token=p["preview_token"], plan_sha256=p["plan_sha256"])
            assert p["warnings_zh"] and p["warning_sha256"]
            for bad in (export, dict(export, confirmed_warning_sha256="0"*64)):
                assert rejected(client, "submit", request_id=str(uuid4()), task=bad) == "invalid"
            export["confirmed_warning_sha256"] = p["warning_sha256"]
            snap = wait(client, submit(client, export), "publishing")
            files = snap["staged"]["files"]
            assert [f["name"] for f in files] == list(names)
            assert snap["staged"]["include_implicit"] is implicit
            mapping = next(f for f in tmp_path.rglob("ntop_mapping.json") if ("tpms_implicit.csv" in {q.name for q in f.parent.iterdir()}) == implicit)
            doc = json.loads(mapping.read_text("utf-8"))
            assert doc["wall"]["delta"] == mesh["delta"] and doc["qc"] == p["qc"]
            assert doc["phase"]["phase_plan_sha256"] == mesh["phase_plan_sha256"]
            card = (mapping.parent / "ntop_formula_zh.md").read_text("utf-8")
            assert "0.01" in card
            ack = dict(v=1, job=snap["job"], outcome="published", plan_sha256=p["plan_sha256"],
                       provenance_sha256=files[-1]["sha256"])
            assert client.call("study.publish_ack", dict(request=ack))["settled"]
        wait(client, submit(client, load))
        assert "error" in client.response(client.send(method, params))

def test_hx_full_quick_and_parametric(tmp_path):
    from tm1.applications.design import record
    from .test_desktop_hx_design import quick_case
    from .test_desktop_hx_matrix import cfg

    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        task = json.loads((FIXTURES / "quick_hx_request.json").read_text("utf-8"))["request"]["task"]
        template = cfg(3, "co2", "sco2", layout="XYZ").to_dict()
        case = record.case_row(quick_case())
        task.update(mode="full_3d", evaluation="full_3d", template_config=template, envelopes_m=[[0.06, 0.03, 0.03]],
                    coarse_grid=[8, 6, 4], fine_grid=[12, 9, 6], k_s_W_mK=16., rho_s_kg_m3=7900.,
                    cases=[{k: case[k] for k in task["cases"][0]}])
        del task["nodes"]
        opened = view(client, wait(client, submit(client, task)))
        assert opened["track"] == "exploration"
        key = opened["rows"]["items"][0]["key"]
        detail = call(client, "detail", key=key)
        assert {m["grid"] for m in detail["metrics"] if "calibration_evidence" in m} == {"coarse", "fine"}
        for choice in detail["choices"]:
            pick = choice["pick"]
            loaded = wait(client, submit(client, dict(kind="load", pick=pick, base=dict(config=template, revision=2))))
            assert loaded["result"]["value"]["mode"] == "locked"
        assert len(detail["choices"]) == 2
        study = optimization("parametric")
        study["base"]["config"] = cfg(layout="", delta=0.01).to_dict()
        study["search"]["n_init"] = 2
        opened = view(client, wait(client, submit(client, study)))
        row = opened["rows"]["items"][0]
        assert row["calibration"]
        detail = call(client, "detail", key=row["key"])
        pick = detail["choices"][0]["pick"]
        loaded = wait(client, submit(client, dict(kind="load", pick=pick, base=study["base"])))
        assert loaded["result"]["value"]["config"]["geometry"]["delta_levelset"] == 0.01


def test_s3_04_s3_05_full_3d_honors_user_settings_and_multi_envelopes(tmp_path):
    from tm1.applications.design import record
    from tm1.file_io.case_io import load_case
    from .test_desktop_hx_design import quick_case
    from .test_desktop_hx_matrix import cfg

    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        task = json.loads((FIXTURES / "quick_hx_request.json").read_text("utf-8"))["request"]["task"]
        template = cfg(3, "co2", "sco2", layout="XYZ").to_dict()
        assert template["geometry"]["k_s_W_mK"] == 16.0 and template["bc_B"]["dir"] == 3
        case = record.case_row(quick_case())
        envelopes = [[0.065, 0.03, 0.03], [0.06, 0.03, 0.03]]
        task.update(
            mode="full_3d", evaluation="full_3d", template_config=template, envelopes_m=envelopes,
            coarse_grid=[8, 6, 4], fine_grid=[12, 9, 6], k_s_W_mK=41.0, rho_s_kg_m3=7900.0,
            arrangement="counter", port_template={"kind": "full_open"},
            height_m=None, max_span_m=None, max_length_m=None,
            cases=[{k: case[k] for k in task["cases"][0]}],
        )
        del task["nodes"]
        done = wait(client, submit(client, task))
        assert done["state"] == "completed", done
        opened = view(client, done)
        rows = opened["rows"]["items"]
        assert len(rows) == 2
        assert len({r["label_zh"] for r in rows}) == 2
        seen_L = set()
        for row in rows:
            detail = call(client, "detail", key=row["key"])
            pick = detail["choices"][0]["pick"]
            loaded = wait(client, submit(client, dict(kind="load", pick=pick, base=dict(config=template, revision=2))))
            val = loaded["result"]["value"]
            assert val["mode"] == "locked"
            seen_L.add(round(val["domain_mm"][0], 3))
            mesh = client.call("geometry.export_study_mesh", dict(
                study_token=val["study_token"], pick=val["source"]["pick"],
                config_sha256=val["source"]["config_sha256"], phase="S", detail="low",
            ))
            assert mesh["geometry_only"] is True and round(mesh["domain_m"][0] * 1000.0, 3) == round(val["domain_mm"][0], 3)
            assert client.call("result.release_block", dict(resource_id=mesh["resource_id"]))["released"]
        assert seen_L == {60.0, 65.0}
        # Verify both coarse and fine case.yaml honor k_s=41.0, counter-flow B dir=1, and template delta=0.12
        cases_yaml = list(tmp_path.rglob("case.yaml"))
        assert len(cases_yaml) >= 3
        for path in cases_yaml:
            snap = load_case(path).config_snapshot
            assert snap["geometry"]["k_s_W_mK"] == 41.0
            assert snap["bc_B"]["dir"] == 1
            assert snap["geometry"]["delta_levelset"] == 0.12

        # R2-02: conflicting partial_template directions vs arrangement must be rejected before solve.
        bad_tpl = dict(
            kind="partial_template",
            side_A=dict(dir=0, in_ctr_frac=0.5, in_w_frac=0.8, out_ctr_frac=0.5, out_w_frac=0.8),
            side_B=dict(dir=3, in_ctr_frac=0.5, in_w_frac=0.8, out_ctr_frac=0.5, out_w_frac=0.8),
        )
        assert rejected(client, "submit", request_id=str(uuid4()), task=dict(task, arrangement="counter", port_template=bad_tpl)) == "invalid"
        bad_cross = dict(bad_tpl, side_B=dict(bad_tpl["side_B"], dir=1))
        assert rejected(client, "submit", request_id=str(uuid4()), task=dict(task, arrangement="cross", port_template=bad_cross)) == "invalid"


def test_r2_03_legacy_full_3d_single_envelope_archive_loads_cleanly():
    from tm1.applications.design.report import ENVELOPE_ID_SCHEME, cid, legacy_cid, match_full_3d_candidates
    from tm1.applications.design.sizing import Design

    d = Design(True, "Gyroid", 7.0, 0.6, 0.03, 0.06, "cross", 0.06 * 0.03 * 0.03, height=0.03)
    d.fixed_template = {"mock": True}
    old_id, new_id = legacy_cid(d), cid(d)
    assert old_id == "Gyroid_l7_t0.6" and new_id.startswith("Gyroid_l7_t0.6_env_")
    legacy_v3d = {"candidates": [{"config_id": old_id, "Lx_m": 0.06, "s_m": 0.03, "height_m": 0.03}]}
    matched = match_full_3d_candidates([d], legacy_v3d)
    assert matched is not None and matched[0]["config_id"] == old_id
    # New versioned scheme rejects legacy unhashed ID; unknown or explicit null schemes are rejected.
    assert match_full_3d_candidates([d], {**legacy_v3d, "candidate_id_scheme": ENVELOPE_ID_SCHEME}) is None
    assert match_full_3d_candidates([d], {**legacy_v3d, "candidate_id_scheme": "unknown_scheme"}) is None
    assert match_full_3d_candidates([d], {**legacy_v3d, "candidate_id_scheme": None}) is None
    # Swapped envelope size rejected even on legacy archive.
    assert match_full_3d_candidates([d], {"candidates": [{"config_id": old_id, "Lx_m": 0.065, "s_m": 0.03, "height_m": 0.03}]}) is None
    # Ambiguous two-envelope legacy archive rejected.
    d2 = Design(True, "Gyroid", 7.0, 0.6, 0.03, 0.065, "cross", 0.065 * 0.03 * 0.03, height=0.03)
    d2.fixed_template = {"mock": True}
    assert match_full_3d_candidates(
        [d, d2],
        {"candidates": [{"config_id": old_id, "Lx_m": 0.06, "s_m": 0.03, "height_m": 0.03}, {"config_id": old_id, "Lx_m": 0.065, "s_m": 0.03, "height_m": 0.03}]},
    ) is None


def test_r3_p2_02_quick_view_preserves_legacy_candidate_label(tmp_path):
    from tm1.applications.design import record
    from tm1.applications.design.report import legacy_cid
    from tm1.applications.design.sizing import Design
    from tm1.applications.optimization import study_view
    from .test_desktop_hx_design import quick_case

    d = Design(True, "Gyroid", 7.0, 0.6, 0.03, 0.06, "cross", 0.06 * 0.03 * 0.03, height=0.03)
    d.fixed_template = {"mock": True}
    d.weight = 0.2
    d.dP_hot_max = 0.01
    d.dP_cold_max = 0.01
    d.T_out_hot_max = 340.0
    d.Re_hot_max = 5000.0
    d.Re_cold_max = 1000.0
    old_id = legacy_cid(d)
    case = quick_case()
    case.desktop_hx_v1 = False
    v3d = dict(
        format="quick_design_verify_3d_v1",
        recommendation_track="exploration",
        recommended=dict(config_id=old_id),
        candidates=[dict(
            config_id=old_id, Lx_m=0.06, s_m=0.03, height_m=0.03,
            track="exploration", fine_flip_reasons=[],
            coarse_conditions=[], fine_conditions=[],
        )],
    )
    record.write(
        tmp_path / record.FILE_NAME,
        cases_file="inline",
        cases=[case],
        options=dict(evaluation="full_3d"),
        designs=[d],
        termination_reason="completed",
        elapsed_s=1.0,
        provenance={},
        verification_3d=v3d,
    )
    viewed = study_view.quick_view(
        tmp_path,
        dict(kind="quick", mode="full_3d", evaluation="full_3d", cases=[record.case_row(case)]),
        {},
    )
    assert viewed["details"][0]["row"]["label_zh"] == old_id
