"""Check the same frozen records as the desktop and exercise archived Study reads."""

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
