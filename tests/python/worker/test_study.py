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
        assert call(client, "caps")["features"]["quick"]["enabled"]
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
