"""Check the same frozen records as the desktop and exercise archived Study reads."""

from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4

import pytest

from tm1.applications.worker.study_report_facts import canonical, seal
from tm1.applications.worker.thread_index import _compact, _scan
from .test_study import (
    _listed, call, desktop_worker, hx_base, optimization, quick, rejected, submit, view, wait,
)

FIXTURES = Path(__file__).resolve().parents[3] / "desktop/tests/fixtures/harness_v2"
IDENT = "249d2fd8-3f4b-4d40-85e5-f84eef027fb9"


def test_frozen_bytes_and_canonical():
    v = json.loads((FIXTURES / "canonical.json").read_bytes())
    assert canonical(v["value"]) == v["canonical"]
    assert seal(v["value"]) == v["digest"]
    assert seal(-0.0) != seal(0.0)
    for invalid in (2**53, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            seal(invalid)
    legacy = (FIXTURES / "legacy.jsonl").read_bytes()
    mixed = (FIXTURES / "mixed.jsonl").read_bytes()
    assert mixed.startswith(legacy)
    assert sha256(legacy).hexdigest() == "9f8a03acb4315d18d09c028e5ddc5ecc7d435fbaa2f70f680eb948599d5f5da5"
    assert sha256(mixed).hexdigest() == "78c45823f3bd20cf72b03686591c122c4747c6afaee5bc92938855b4d73de5eb"
    for name, data in (("legacy", legacy), ("mixed", mixed)):
        previous = "0" * 64
        for n, line in enumerate(data.splitlines(), 1):
            record = json.loads(line)
            event = record["event"]
            assert event["seq"] == n and event["prev_hash"] == previous
            previous = sha256(_compact(event)).hexdigest()
            assert record["hash"] == previous
        path = FIXTURES / (name + ".jsonl")
        with path.open("rb") as f:
            state, item = _scan(f, IDENT)
        assert state == "ok" and item[3] == previous
        assert path.read_bytes() == data


@pytest.mark.parametrize("name,n,op,value", json.loads((FIXTURES / "mutations.json").read_bytes()))
def test_dual_reader_rejection(name, n, op, value):
    lines = (FIXTURES / "mixed.jsonl").read_bytes().splitlines(keepends=True)
    event = json.loads(lines[n - 1])["event"]
    payload = json.loads(event["payload"])
    if op in ("version", "seq"):
        event["schema_version" if op == "version" else "seq"] = value
    elif op == "duplicate":
        event["payload"] = event["payload"].replace("{", '{"seq":15,', 1)
    elif op == "extra" or op.startswith("/"):
        node = payload
        keys = op.strip("/").split("/")
        for key in keys[:-1]:
            node = node[int(key)] if isinstance(node, list) else node[key]
        key = keys[-1]
        node[int(key) if isinstance(node, list) else key] = value
        if n in (14, 15, 17):
            field = "study_proposal_hash" if n == 17 else "id"
            del payload[field]
            payload[field] = seal(payload)
        event["payload"] = _compact(payload).decode()
    digest = "0" * 64 if op == "hash" else sha256(_compact(event)).hexdigest()
    data = b"".join(lines[:n - 1]) + _compact(dict(event=event, hash=digest)) + b"\n"
    if op == "repeat":
        event.update(seq=n + 1, prev_hash=digest)
        data += _compact(dict(event=event, hash=sha256(_compact(event)).hexdigest())) + b"\n"
    if name == "higher":
        assert _scan(BytesIO(data), IDENT) == ("newer", None)
    elif name == "truncated":
        assert _scan(BytesIO(data[:-1]), IDENT) == ("truncated", None)
    else:
        with pytest.raises(ValueError):
            _scan(BytesIO(data), IDENT)


def _request(client, task):
    plan = call(client, "report_plan", task=task)
    assert plan["task_sha256"] == seal(task)
    return dict(task=task, request_id=str(uuid4()), compute_sha256=plan["compute_sha256"],
                origin=dict(thread_id=str(uuid4()), proposal_seq=7, study_proposal_hash="d" * 64,
                            task_sha256=plan["task_sha256"]))


def _pick(client, job):
    key = view(client, job)["rows"]["items"][0]["key"]
    return call(client, "detail", key=key)["choices"][0]["pick"]


def test_quick_screening_receipt_and_restart(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        defaults = call(client, "caps")["defaults"]
        task = quick()
        task.update({k: defaults[k] for k in ("desktop_hx_v1", "resources_sha256", "parameter_version")})
        req = _request(client, task)
        rid = req["request_id"]
        assert call(client, "report_lookup", request_id=rid) == {"found": False}
        assert rejected(client, "report_submit", **dict(req, compute_sha256="0" * 64)) == "request_conflict"
        snap = wait(client, call(client, "report_submit", **req))
        hit = call(client, "report_lookup", request_id=rid)
        assert hit["origin"] == req["origin"] and hit["job"] == snap["job"]
        assert call(client, "report_submit", **req)["job"] == hit["job"]
        bad = dict(req, origin=dict(req["origin"], proposal_seq=8))
        assert rejected(client, "report_submit", **bad) == "request_conflict"
        pick = _pick(client, snap)
        col = call(client, "report_facts", pick=pick)["column"]
        assert col["integrity"] == "screening_verified" and col["eligibility"] == "unverified"
        assert col["metrics"] and all(k.startswith("screening_") for k in col["metrics"])
        ref = col["reference"]
        assert all(ref[k] is None for k in ("result_id", "result_sha256", "metrics_sha256"))
    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True) as (client, _):
        assert len(_listed(client)) == 1
        assert call(client, "report_lookup", request_id=rid) == hit
        assert call(client, "report_facts", pick=pick, expected=ref)["column"] == col
        bad = dict(ref, config_sha256="0" * 64)
        assert rejected(client, "report_facts", pick=pick, expected=bad) == "stale_source"


def test_archived_continuous_without_token_and_offline_quality(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        task = optimization("continuous")
        task["base"] = hx_base()
        task["search"]["n_init"] = 1
        task["smoothness"] = dict(kind="spline_gradient_v1", max_grad_L=0.05, max_grad_t=0.02)
        pick = _pick(client, wait(client, submit(client, task)))
    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True) as (client, _):
        _listed(client)
        facts = call(client, "report_facts", pick=pick)
        col = facts["column"]
        assert facts["quality"] is None and col["integrity"] == "result_verified"
        assert col["smoothness_checks"] and col["calibration_evidence"]["stage"] == "solved"
        assert col["axes_sha256"] and col["actual_shape"] and col["condition"] == pick["condition_id"]
        assert "study_token" not in str(facts) and str(tmp_path) not in str(facts)
        ref = col["reference"]
        for k in ("config_sha256", "metrics_sha256", "result_sha256"):
            assert rejected(client, "report_facts", pick=pick, expected=dict(ref, **{k: "0" * 64})) == "stale_source"
        bad = dict(pick, key=dict(pick["key"], ref=dict(pick["key"]["ref"], revision=99)))
        assert rejected(client, "report_facts", pick=bad)
        preview = dict(kind="preview", source=dict(kind="candidate", pick=pick),
                       sample=dict(route="phase_v2", counts=[2, 2, 2], sampling="boundaries", min_wall_mm=1.0))
        req = _request(client, preview)
        snap = wait(client, call(client, "report_submit", **req))
        quality = call(client, "report_facts", pick=pick, expected=ref)["quality"]
        assert quality["reference"] == ref and quality["plan_sha256"] == snap["result"]["value"]["plan_sha256"]
        assert quality["metrics"]["min_normal_mm"]["unit"] == "mm"
        hit = call(client, "report_lookup", request_id=req["request_id"])
        assert hit["quality"] == quality and hit["origin"] == req["origin"]
        assert "preview_token" not in str(hit)
        for kind in ("ntop_save", "ntop_configure", "ntop_build", "ntop_recover", "export", "load"):
            assert rejected(client, "report_plan", task=dict(preview, kind=kind))
    with desktop_worker(tmp_path, f"{uuid4()}-3", hx=True) as (client, _):
        _listed(client)
        assert call(client, "report_lookup", request_id=req["request_id"]) == hit
        assert call(client, "report_facts", pick=pick, expected=ref)["quality"] is None
        receipt = tmp_path / "v1/studies/_requests" / (req["request_id"] + ".json")
        changed = json.loads(receipt.read_bytes())
        changed["report_quality"]["state"] = "pass"
        receipt.write_text(json.dumps(changed), encoding="utf-8")
        assert rejected(client, "report_lookup", request_id=req["request_id"]) == "evidence_invalid"
        metrics = next(tmp_path.rglob("metrics.json"))
        metrics.write_bytes(metrics.read_bytes() + b" ")
        assert rejected(client, "report_facts", pick=pick, expected=ref)


def test_direct_quick_resolves_each_condition_and_grid(tmp_path):
    from tm1.applications.design import record
    from .test_desktop_hx_design import quick_case
    from .test_desktop_hx_matrix import cfg
    from .test_study import FIXTURES as STUDY

    task = json.loads((STUDY / "quick_hx_request.json").read_bytes())["request"]["task"]
    case = record.case_row(quick_case())
    first = {k: case[k] for k in task["cases"][0]}
    task.update(mode="full_3d", evaluation="full_3d", template_config=cfg(3, "co2", "sco2", layout="XYZ").to_dict(),
                envelopes_m=[[0.06, 0.03, 0.03]], coarse_grid=[8, 6, 4], fine_grid=[12, 9, 6],
                k_s_W_mK=16., rho_s_kg_m3=7900., cases=[first, dict(first, case=2, T_in_hot_K=355.)])
    del task["nodes"]
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (c, _):
        key = view(c, wait(c, submit(c, task)))["rows"]["items"][0]["key"]
        results = set()
        prior = None
        for choice in call(c, "detail", key=key)["choices"]:
            pick = choice["pick"]
            col = call(c, "report_facts", pick=pick)["column"]
            assert col["actual_shape"] == task[pick["grid"] + "_grid"]
            assert col["condition"] == pick["condition_id"]
            assert col["inlets"]["A"]["T_in_K"] == task["cases"][int(col["condition"]) - 1]["T_in_hot_K"]
            assert col["calibration_evidence"]["config_sha256"] == col["reference"]["config_sha256"]
            if prior:
                assert rejected(c, "report_facts", pick=pick, expected=prior) == "stale_source"
            prior = col["reference"]
            results.add(prior["result_id"])
        assert len(results) == 4


def test_closed_report_config():
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker.study_protocol import validate
    fixture = Path(__file__).parent / "fixtures/study_v1/continuous_hx_request.json"
    cfg = json.loads(fixture.read_bytes())["request"]["task"]["base"]["config"]
    with pytest.raises(ProtocolError):
        validate(cfg, "ReportConfig", "config")
    for k in ("source", "applicability"):
        del cfg["sco2_nu"][k]
    validate(cfg, "ReportConfig", "config")
    for k, v in (("path", "docs/file"), ("Nx", True)):
        with pytest.raises(ProtocolError):
            validate({**cfg, "solver": {**cfg["solver"], k: v}}, "ReportConfig", "config")


def test_parametric_origin_binds_the_exact_accepted_task(tmp_path):
    from .test_desktop_hx_matrix import cfg

    task = optimization("parametric")
    task["base"]["config"] = cfg(layout="", delta=0.01).to_dict()
    task["search"]["n_init"] = 2
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        req = _request(client, task)
        other = dict(task, search=dict(task["search"], seed=44))
        assert rejected(client, "report_submit", **dict(req, task=other)) == "request_conflict"
        assert call(client, "report_lookup", request_id=req["request_id"]) == {"found": False}
        snap = wait(client, call(client, "report_submit", **req))
        hit = call(client, "report_lookup", request_id=req["request_id"])
        pick = _pick(client, snap)
        ref = pick["key"]["ref"]
        assert hit["job"] == snap["job"] and hit["kind"] == "parametric" and hit["origin"] == req["origin"]
        assert (hit["study_id"], hit["attempt_id"]) == (ref["study_id"], ref["attempt_id"])
        assert call(client, "report_basis", ref=ref)["original"] == task
        col = call(client, "report_facts", pick=pick)["column"]
        assert col["kind"] == "parametric" and col["reference"]["pick"] == pick


def _adjoint_proposal(client, source, ident):
    basis = call(client, "report_basis", ref=source)
    assert not basis["read_only"] and basis["ref"] == source
    task = basis["original"]
    plan = call(client, "report_plan", task=task)
    assert plan["task_sha256"] == seal(task)
    projection = deepcopy(task)
    nu = projection["base"]["config"]["sco2_nu"]
    del nu["source"], nu["applicability"]
    text = "伴随优化 study1"
    proposal = dict(format="StudyProposal/v1", thread_id=ident, user_seq=2, user_sha256=sha256(text.encode()).hexdigest(),
                    source_refs=[source], base_sha256=seal(task), kind="adjoint", task=projection, grounding=[],
                    cost=dict(basis["adjoint"]["cost"], threads=plan.pop("threads")),
                    warnings=["未列出的参数沿用所选研究，请逐项核对。"], **plan)
    proposal["study_proposal_hash"] = seal(proposal)
    origin = dict(thread_id=ident, proposal_seq=3, study_proposal_hash=proposal["study_proposal_hash"],
                  task_sha256=plan["task_sha256"])
    req = dict(task=task, request_id=str(uuid4()), origin=origin, compute_sha256=plan["compute_sha256"])
    return text, proposal, req


def test_adjoint_official_pair_manual_proposal_and_lost_reply(tmp_path):
    from .test_adjoint_study import attempt, task
    from .test_thread_index import check_adjoint_replay

    ident = str(uuid4())
    original = task(steps=2)
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (c, _):
        source = view(c, wait(c, submit(c, original)))["ref"]
        text, proposal, req = _adjoint_proposal(c, source, ident)
        assert req["task"] == original and "docs/" not in str(proposal)
        assert proposal["cost"] == dict(threads=proposal["cost"]["threads"], evaluations=32, steps=2,
                                        control_dim=16, grid=[6, 4, 4], solves_bound=130,
                                        official_recomputes=2, qc="on_demand")
        rid = req["request_id"]
        assert call(c, "report_lookup", request_id=rid) == {"found": False}
        for extra in (dict(automatic=True), dict(research_handoff=True), dict(study_token="secret")):
            assert rejected(c, "report_submit", **req, **extra)
        for kind in ("continuous", "quick", "resume", "ntop_build", "export", "load"):
            assert rejected(c, "report_plan", task=dict(original, kind=kind))
        changed = dict(original, adjoint=dict(original["adjoint"], steps=1))
        for invalid in (dict(req, task=changed), dict(req, compute_sha256="0"*64)):
            assert rejected(c, "report_submit", **invalid) == "request_conflict"
        assert len(_listed(c)) == 1 and call(c, "report_lookup", request_id=rid) == {"found": False}
        # Drop the submit result. Only the durable lookup may supply the job identity.
        call(c, "report_submit", **req)
        receipt = call(c, "report_lookup", request_id=rid)
        assert receipt["origin"] == req["origin"] and receipt["kind"] == "adjoint"
        done = wait(c, receipt)
        assert done["study_id"] != source["study_id"]
        after = call(c, "report_lookup", request_id=rid)
        assert after["job"] == receipt["job"] and after["settled"]
        folder = attempt(tmp_path, done)
        before = {f: sha256(f.read_bytes()).digest() for f in folder.rglob("*") if f.is_file()}

    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True, engine_commit="a"*40) as (c, _):
        refreshed = call(c, "report_plan", task=original)
        assert refreshed["task_sha256"] == proposal["task_sha256"]
        assert refreshed["engine_sha256"] != proposal["engine_sha256"]
        assert len(_listed(c)) == 2

    with desktop_worker(tmp_path, f"{uuid4()}-3", hx=True) as (c, _):
        studies = _listed(c)
        assert len(studies) == 2 and call(c, "report_lookup", request_id=rid) == after
        ref = studies[done["study_id"]]["head"]
        basis = call(c, "report_basis", ref=ref)
        assert basis["ref"] == ref and basis["original"] == original
        projection = basis["adjoint"]
        report = json.loads((folder / "out/optimization.json").read_bytes())
        assert report["format"] == projection["format"] == "optimization_adjoint_v1"
        assert projection["states"] == dict(recompute="passed", comparison="improved", physical="passed",
                                            design="rejected", qc="not_run", handoff="disabled")
        assert projection["trace"]["accepted_steps"] == 2
        assert projection["trace"]["max_linear_residual"] == max(x["linear_residual"] for x in report["history"])
        assert projection["trace"]["max_replay_defect"] == max(x["replay_defect"] for x in report["history"])
        assert len(projection["references"]) == 2
        columns = []
        for i, expected in enumerate(projection["references"]):
            pick = expected["pick"]
            facts = call(c, "report_facts", pick=pick, expected=expected)
            col = facts["column"]
            columns.append(col)
            a = col["adjoint"]
            role = ("baseline", "candidate")[i]
            official = report["official"][role]
            assert a["source"] == "official" and a["role"] == role and a["source_step"] == 2*i
            assert pick["key"] == dict(ref=ref, index=i, row_sha256=official["row_sha256"])
            assert a["control_sha256"] == official["control_sha256"] and a["control_shape"] == [2]*3
            assert a["comparison"] == report["certification"]["comparison"]
            assert a["states"] == projection["states"] and a["trace"] == projection["trace"]
            assert a["design_reasons"] == ["calibration_transfer"] and "continuous_field" in a["calibration_warnings"]
            for key, value in official["metrics"].items():
                assert col["metrics"][key] == dict(status="available", value=value, unit=official["units"][key])
            assert col["metrics"]["Q_adv_A"]["value"] != report["history"][2*i]["Q_adv_A_W"]
            assert col["metrics"]["mass_flow_A"]["unit"] == "kg/s"
            assert not facts["verify"] and not facts["quality"]
            assert all(word not in str(facts) for word in (
                str(tmp_path), "study_token", "preview_token", "controls_mm", "x_decision", "history", "checkpoint",
                "Q_adv_A_W", "branch_fingerprint", "research_acknowledgment_sha256"))
            assert rejected(c, "report_facts", pick=pick, expected=projection["references"][1-i]) == "stale_source"
            forged = dict(pick, key=dict(pick["key"], index=2, row_sha256=report["history"][-1]["control_sha256"]))
            assert rejected(c, "report_facts", pick=forged) == "stale_source"
        check_adjoint_replay(tmp_path, text, proposal, req, after, columns)
        assert rejected(c, "report_basis", ref=dict(ref, revision=ref["revision"]+1)) == "stale_revision"
        assert rejected(c, "report_basis", ref=dict(ref, attempt_id=source["attempt_id"]))
        assert call(c, "report_lookup", request_id=rid) == after and len(_listed(c)) == 2
        assert {f: sha256(f.read_bytes()).digest() for f in folder.rglob("*") if f.is_file()} == before
        metrics = folder / "out/official/baseline/metrics.json"
        metrics.write_bytes(metrics.read_bytes() + b" ")
        assert rejected(c, "report_basis", ref=ref) == "evidence_invalid"
        assert rejected(c, "report_facts", pick=projection["references"][1]["pick"]) == "evidence_invalid"


@pytest.mark.parametrize("fluid", ["co2", "sco2"])
def test_adjoint_mixed_controls_keep_qc_separate_from_consent(tmp_path, fluid):
    from .test_adjoint_study import attempt, task
    from tm1.applications.worker.thread_index import _column

    original = task(qc="after_solve")
    original["base"]["config"]["fluid_A"].update(
        type=fluid, mass_flow_kg_s=None, u_mps=.1, T_in_K=335., P_in_Pa=8e6)
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (c, _):
        done = wait(c, submit(c, original))
        ref = view(c, done)["ref"]
        report = json.loads((attempt(tmp_path, done) / "out/optimization.json").read_bytes())
        _, p, req = _adjoint_proposal(c, ref, str(uuid4()))
        assert p["cost"]["qc"] == "after_solve" and req["task"] == original
        assert not call(c, "report_lookup", request_id=req["request_id"])["found"]
        selected = call(c, "report_basis", ref=ref)["adjoint"]
        assert selected["states"]["qc"] == "warn" and selected["states"]["handoff"] == "research_only"
        for r in selected["references"]:
            col = call(c, "report_facts", pick=r["pick"], expected=r)["column"]
            _column(col)
            assert col["inlets"]["A"]["type"] == fluid and col["inlets"]["A"]["control"] == "velocity"
            assert col["inlets"]["B"]["control"] == "mass"
            a = col["adjoint"]
            assert a["states"] == report["certification"]["states"]
            assert a["qc_warnings"] == report["quality"]["qc"]["warnings"] and a["qc_warnings"]
            assert a["comparison"]["inlet_mass_change_kg_s"]["A"] != 0
            assert a["comparison"] == report["certification"]["comparison"]
            assert not any(k in str(a) for k in ("token", "acknowledgment", "export_allowed", "controls_mm"))
        assert len(_listed(c)) == 1


def test_adjoint_selected_old_attempt_never_follows_head(tmp_path):
    from .test_adjoint_study import _wait_barrier, _worker_hook, task

    env = _worker_hook(tmp_path, """
if '--job-child' in sys.argv:
    from tm1.applications.optimization.adjoint_study import Journal
    stage = Journal.stage
    def pause_at_commit(self, event):
        stage(self, event)
        if event['stage'] == 'checkpoint':
            barrier()
    Journal.stage = pause_at_commit
""")
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (c, _):
        active = submit(c, task())
        release = _wait_barrier(tmp_path)
        try:
            call(c, "control", job=active["job"], action="pause")
        finally:
            release.touch()
        old = view(c, wait(c, active, "paused"))["ref"]
        new = view(c, wait(c, submit(c, dict(kind="resume", ref=old))))["ref"]
        assert old["attempt_id"] != new["attempt_id"]
        assert rejected(c, "report_basis", ref=old) == "stale_revision"
        pinned = dict(old, revision=new["revision"])
        selected = call(c, "report_basis", ref=pinned)
        assert selected["read_only"] and selected["ref"] == pinned and selected["count"] == 0
        assert selected["adjoint"]["references"] == [] and selected["adjoint"]["states"]["recompute"] == "pending"
        assert call(c, "report_basis", ref=new)["count"] == 2
