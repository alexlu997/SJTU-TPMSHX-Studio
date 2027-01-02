"""Check the shared Study vectors and the Worker admission rules."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from tm1.applications.protocol.catalog import Catalog
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.study_protocol import (
    ADJOINT_CERTIFICATION_STATES,
    ADJOINT_DEFAULTS,
    ADJOINT_REPORT_FORMAT,
    ADJOINT_STAGES,
    LIMITS,
    research_acknowledgment_sha256,
    validate,
    validate_adjoint_export,
    validate_adjoint_job,
    validate_adjoint_resources,
    validate_request,
)
from tm1.applications.worker.study_security import digest, unique

FIXTURES = Path(__file__).parent / "fixtures" / "study_v1"
DOC = Path(__file__).resolve().parents[3] / "docs/desktop-contracts/06-adjoint-study.md"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_bytes(), object_pairs_hook=unique)["request"]


def golden_vectors():
    """Expand the same JSON examples for Python, Node and Rust."""
    block = DOC.read_text(encoding="utf-8").split("```json\n")[1].split("\n```")[0]
    vectors = json.loads(block, object_pairs_hook=unique)
    base = fixture("continuous_hx_request")["task"]["base"]
    for section, changes in vectors.pop("base_patch").items():
        base["config"][section].update(changes)
    task = dict(vectors.pop("task_fields"), base=base)
    trace = vectors["trace"]
    vectors["submit"] = dict(v=1, op="submit", request_id=trace["job"]["request_id"], task=task)
    history = dict(trace, ref=vectors["open_design"]["pick"]["key"]["ref"])
    del history["job"]
    vectors["history"] = history
    save = dict(vectors["research_save"])
    vectors["export"] = dict(v=save.pop("v"), op="submit", request_id=save.pop("request_id"),
                             task=dict(kind="export", **save))
    return vectors


@pytest.fixture
def vectors():
    return golden_vectors()


def test_branch_diagnostics_require_a_complete_geometry_witness():
    validate(None, "AdjointDFSide?", "df_side")
    validate("right", "AdjointDFSide?", "df_side")
    with pytest.raises(ProtocolError):
        validate("left", "AdjointDFSide?", "df_side")
    geometry = dict(stage="geometry", branch="df_snap", branch_policy="reject", axis="L",
                    coefficient="K", node_distance_mm=1e-12, affected_cells=24,
                    left_derivative=1., right_derivative=0., jump=1.)
    validate(geometry, "AdjointNonsmooth", "nonsmooth")
    for field in geometry:
        with pytest.raises(ProtocolError):
            validate({k: v for k, v in geometry.items() if k != field}, "AdjointNonsmooth", "nonsmooth")


def test_shared_golden_vectors(vectors):
    catalog = Catalog(desktop_history=True, desktop_hx=True)
    for key in ("submit", "trace", "history", "open_design", "export"):
        request = vectors[key]
        method = "study." + request["op"]
        assert method in catalog.operations
        catalog.validate(method, "params", {"request": request})
        with pytest.raises(ProtocolError):
            catalog.validate(method, "params", {"request": request, "lease": True})
    task = vectors["submit"]["task"]
    assert digest(task) == "6890647fa1bcb5627662e2a6be9ada693daa6f4d67a979504ab541201a06a8ca"
    assert all(task[k] == ADJOINT_DEFAULTS[k] for k in ("field_spec", "smoothness", "adjoint"))
    assert ADJOINT_DEFAULTS["grid"] == [12, 8, 8] and ADJOINT_DEFAULTS["inlet_mode"] == "mass"
    assert {k: LIMITS[k] for k in LIMITS if k.startswith("adjoint_")} == dict(
        adjoint_max_cells=3456, adjoint_max_flow_dof_per_side=14000,
        adjoint_max_total_dof=38000, adjoint_max_steps=20, adjoint_max_evaluations=128,
        adjoint_trace_page_limit=64,
    )
    assert ADJOINT_REPORT_FORMAT == "optimization_adjoint_v1"
    assert ADJOINT_STAGES == (
        "preparing", "primal", "replay", "adjoint", "line_search", "checkpoint",
        "official_baseline", "official_candidate", "qc", "sealing",
    )
    assert ADJOINT_CERTIFICATION_STATES == {
        "recompute": ("pending", "running", "passed", "failed"),
        "comparison": ("improved", "no_gain", "constraint_failed", "unavailable"),
        "physical": ("passed", "failed", "unverified"),
        "design": ("eligible", "rejected", "unverified"),
        "qc": ("not_run", "pass", "warn", "fail", "unresolved"),
        "handoff": ("disabled", "ready", "research_only", "pending", "published", "unknown"),
    }
    validate(vectors["states"], "AdjointStates", "states")
    validate(vectors["research_save"], "ResearchSave", "request")
    with pytest.raises(ProtocolError):
        validate(vectors["research_save"], "Save", "request")


@pytest.mark.skipif(shutil.which("node") is None, reason="The cross-language check needs Node.")
def test_node_reconstructs_worker_vectors(vectors):
    script = r"""
const assert = require('node:assert/strict')
const fs = require('node:fs')
const {createHash} = require('node:crypto')
const read = file => fs.readFileSync(file, 'utf8')
const doc = read('docs/desktop-contracts/06-adjoint-study.md')
const data = JSON.parse(doc.split('```json')[1].split('```')[0])
const fixture = JSON.parse(read('tests/python/worker/fixtures/study_v1/continuous_hx_request.json'))
const base = fixture.request.task.base
for (const [section, patch] of Object.entries(data.base_patch)) Object.assign(base.config[section], patch)
const {trace, open_design, states, research_save} = data
const {job, ...page} = trace
const history = {...page, ref: open_design.pick.key.ref}
const submit = {v:1, op:'submit', request_id:job.request_id, task:{...data.task_fields, base}}
const {v, request_id, ...fields} = research_save
const save = {v, request_id, op:'submit', task:{kind:'export', ...fields}}
assert.deepEqual({submit, trace, history, open_design, states, research_save, export:save}, JSON.parse(read(0)))
const bytes = JSON.stringify(['research_unqualified', 'phase_v2', fields.plan_sha256])
assert.equal(createHash('sha256').update(bytes).digest('hex'), fields.research_acknowledgment_sha256)
"""
    subprocess.run(["node", "-e", script], check=True, cwd=DOC.parents[2], input=json.dumps(vectors).encode())


def test_catalog_keeps_unavailable_features_closed(vectors):
    hx = Catalog(desktop_history=True, desktop_hx=True)
    for cat in (Catalog(), Catalog(desktop_history=True), Catalog(mcp_routes=True)):
        assert {"study.trace", "study.open_design"}.isdisjoint(cat.operations)
    task = vectors["submit"]["task"]
    plan = dict(v=1, op="report_plan", task=task)
    origin = dict(thread_id=vectors["trace"]["job"]["job_id"], proposal_seq=1,
                  study_proposal_hash="1" * 64, task_sha256="2" * 64)
    submit = dict(vectors["submit"], op="report_submit", origin=origin, compute_sha256="3" * 64)
    for request in (plan, submit, vectors["trace"], vectors["history"], vectors["open_design"],
                    vectors["submit"], vectors["export"]):
        method = "study." + request["op"]
        hx.validate(method, "params", dict(request=request))
        with pytest.raises(ProtocolError) as error:
            hx.handler(method)(None, request=request)
        code = "handoff_disabled" if request == vectors["export"] else "adjoint_unsupported"
        assert error.value.data["code"] == "study." + code
    with pytest.raises(ProtocolError):
        validate_request("study.report_plan", dict(plan, task=vectors["export"]["task"]))


@pytest.mark.parametrize("steps,evaluations", [(1, 2), (20, 21), (20, 128)])
def test_product_limits(vectors, steps, evaluations):
    request = vectors["submit"]
    task = request["task"]
    task["base"]["config"]["solver"].update(Nx=24, Ny=12, Nz=12)
    field = task["field_spec"]
    field.update(n_ctrl_x=8, n_ctrl_y=8, n_ctrl_z=8)
    task["adjoint"].update(steps=steps, max_evaluations=evaluations, qc="after_solve",
                           branch_policy="one_sided", smooth_weight=0, pressure_factor=[1, 1.05])
    validate_request("study.submit", request)
    assert LIMITS["decision_dim"] == 1024
    validate_adjoint_resources(field, [24, 12, 12], [14000, 14000], 38000)
    for grid, flow, total in (
        ([25, 12, 12], [13500, 13500], 37000),
        ([24, 12, 12], [14001, 13000], 37000),
        ([24, 12, 12], [13000, 14001], 37000),
        ([24, 12, 12], [14000, 14000], 38001),
        ([24, 12, 12], [14000], 38000),
        ([24, 12, 12], [True, 13000], 37000),
        ([24, 12, 12], [13000, 13000], True),
        ([24, 12, 7], [10000, 10000], 27000),
    ):
        with pytest.raises(ProtocolError):
            validate_adjoint_resources(field, grid, flow, total)


@pytest.mark.parametrize("key,bad", [
    ("steps", [True, False, 1.0, 0, -1, 21]),
    ("max_evaluations", [True, 4.0, 3, 129]),
    ("initial_mm", [[True, 0.48], [7.3], [0, 0.48], [7.02, 0.48], [7.3, 0.499]]),
    ("filter_radius_m", [[0, 1], [1, -1], [1, 1, 1], [1, True], [1, float("nan")]]),
    ("min_wall_mm", [False, 0, -1, 0.48, float("inf")]),
    ("pressure_factor", [[1], [1, 1, 1], [1, 0.99], [0.8, 1], [True, 1], [1, float("inf")]]),
    ("smooth_weight", [True, -0.01, float("nan")]),
    ("penalty", [False, 0, -2, float("inf")]),
    ("branch_policy", ["automatic", None]),
    ("qc", ["skip", False]),
])
def test_config_is_closed_and_finite(vectors, key, bad):
    request = vectors["submit"]
    settings = request["task"]["adjoint"]
    del settings[key]
    with pytest.raises(ProtocolError):
        validate_request("study.submit", request)
    for value in bad:
        settings[key] = value
        with pytest.raises(ProtocolError):
            validate_request("study.submit", request)


@pytest.mark.parametrize("field", [
    "search", "conditions", "objective_mode", "mass_requirements", "parametric_space",
    "parametric_requirements", "seed", "method", "kind_override", "research_handoff",
])
def test_no_foreign_fields(vectors, field):
    request = vectors["submit"]
    for key in (None, "adjoint", "field_spec", "smoothness"):
        task = request["task"]
        obj = task if key is None else task[key]
        obj[field] = None
        with pytest.raises(ProtocolError):
            validate_request("study.submit", request)
        del obj[field]


@pytest.mark.parametrize("patch", [
    {"n_ctrl_x": 1}, {"n_ctrl_y": True}, {"n_ctrl_z": 2.0}, {"symmetric_y": True},
    {"symmetric_y": 0}, {"spline_order": True}, {"spline_order": 2},
    {"n_ctrl_x": 9, "n_ctrl_y": 8, "n_ctrl_z": 8}, {"n_ctrl_z": 9},
    {"L_bounds": [3.99, 7.6]}, {"t_bounds": [0.405, 0.601]}, {"t_bounds": [0.5, 0.405]},
])
def test_invalid_control_grid_or_bounds(vectors, patch):
    request = vectors["submit"]
    request["task"]["field_spec"].update(patch)
    with pytest.raises(ProtocolError):
        validate_request("study.submit", request)


def test_axis_limit_and_actual_case(vectors):
    request = vectors["submit"]
    task = request["task"]
    cfg = task["base"]["config"]
    cfg["solver"].update(Nx=33, Ny=4, Nz=4)
    task["field_spec"].update(n_ctrl_x=32, n_ctrl_y=2, n_ctrl_z=2)
    validate_request("study.submit", request)
    for obj, key, value in (
        (task["field_spec"], "n_ctrl_x", 33),
        (task["field_spec"], "n_ctrl_z", None),
        (cfg["solver"], "Ny", 32),
        (cfg["geometry"], "delta_levelset", 0.1),
        (task, "topology", "Diamond"),
        (task, "smoothness", {"kind": "spline_gradient_v1"}),
        (task, "adjoint", None),
    ):
        old = obj.pop(key)
        if value is not None:
            obj[key] = value
        with pytest.raises(ProtocolError):
            validate_request("study.submit", request)
        obj[key] = old


def test_generic_job_uses_the_same_limits_and_stays_disabled(vectors):
    task = dict(vectors["submit"]["task"])
    config = task.pop("base")["config"]
    args = dict(task, config=config, workers=1, output_dir="out")
    validate_adjoint_job(args)
    for patch in (dict(conditions=None), dict(workers=True), dict(base={}), dict(output_dir=""),
                  dict(adjoint=dict(task["adjoint"], steps=True)), dict(research_handoff=True)):
        with pytest.raises(ProtocolError):
            validate_adjoint_job(dict(args, **patch))
    for cat in (Catalog(), Catalog(mcp_routes=True)):
        with pytest.raises(ProtocolError) as error:
            cat.validate("optimization.study", "args", args)
        assert error.value.data["code"] == "study.adjoint_unsupported"
        with pytest.raises(ProtocolError):
            cat.validate("job.submit", "params", dict(route="optimization.study", idempotency_key="k",
                                                       cpu_limit=1, args=args))
        for bad in (vectors["export"]["task"], dict(task=vectors["export"]["task"])):
            with pytest.raises(ProtocolError):
                cat.validate("optimization.export_ntop", "args", bad)


@pytest.mark.parametrize("source", ["trace", "history"])
def test_trace_cursor_and_exclusive_identity(vectors, source):
    req = vectors[source]
    validate_request("study.trace", dict(req, after_seq=2**53 - 1, limit=1))
    for key, values in (("limit", (0, 65, True, 1.0, None)), ("after_seq", (-1, True, 0.0, 2**53, None))):
        for value in values:
            with pytest.raises(ProtocolError):
                validate_request("study.trace", dict(req, **{key: value}))
    for bad in (
        dict(req, job=vectors["trace"]["job"], ref=vectors["history"]["ref"]),
        dict(v=1, op="trace", after_seq=0, limit=1),
        dict(req, job=None), dict(req, ref=None), dict(req, cursor=None), dict(req, v=True),
    ):
        with pytest.raises(ProtocolError):
            validate_request("study.trace", bad)
    with pytest.raises(ProtocolError):
        validate_request("study.status", req)


def test_read_ticket_never_carries_write_authority(vectors):
    req = vectors["open_design"]
    pick = req["pick"]
    for bad in (dict(req, base={}), dict(req, study_token="a" * 64), dict(req, pick=dict(pick, grid="screening")),
                dict(req, pick=dict(pick, key=dict(pick["key"], index=True))),
                dict(req, pick=dict(pick, key=dict(pick["key"], row_sha256="bad")))):
        with pytest.raises(ProtocolError):
            validate_request("study.open_design", bad)
    caps = dict(export_field_block=True, export_field_group=True, cached_quality=True, export_study_mesh=True)
    ticket = dict(study_token="a" * 64, pick=pick, config_sha256="b" * 64,
                  result_id=vectors["trace"]["job"]["job_id"], expires_utc="2027-01-02T10:00:00Z",
                  read_capabilities=caps)
    validate(ticket, "DesignTicket", "result")
    for patch in (dict(result_id=None), dict(read_capabilities=dict(caps, save=True)), dict(load=True)):
        with pytest.raises(ProtocolError):
            validate(dict(ticket, **patch), "DesignTicket", "result")


@pytest.fixture
def preview(vectors):
    save = vectors["research_save"]
    return dict(route="phase_v2", preview_token=save["preview_token"], plan_sha256=save["plan_sha256"],
                export_allowed=True, warning_sha256=save["confirmed_warning_sha256"],
                research_acknowledgment_sha256=save["research_acknowledgment_sha256"],
                states=vectors["states"], watermark="research_unqualified",
                design=dict(status="rejected", eligible=False, reasons=["model_scope", "calibration_transfer"]))


def test_research_consent_is_distinct_and_offline(vectors, preview):
    request = vectors["export"]
    task = request["task"]
    ack = "research_acknowledgment_sha256"
    assert research_acknowledgment_sha256(task["plan_sha256"]) == task[ack]
    validate_adjoint_export(task, preview)
    for key in ("research_handoff", ack, "route"):
        with pytest.raises(ProtocolError):
            validate_request("study.submit", dict(request, task={k: v for k, v in task.items() if k != key}))
    for patch in (dict(research_handoff=False), dict(research_handoff=1), dict(route="csv_v1"),
                  dict(mode="remote"), dict(confirmed_transfer_sha256="e" * 64),
                  {ack: task["confirmed_warning_sha256"]}, {ack: None}, {ack: "F" * 64},
                  {ack: "0" * 64}, dict(plan_sha256="1" * 64)):
        with pytest.raises(ProtocolError):
            validate_request("study.submit", dict(request, task=dict(task, **patch)))
    for kind in ("ntop_build", "ntop_check"):
        ntop = fixture(kind)
        for key in ("research_handoff", ack):
            with pytest.raises(ProtocolError):
                validate(dict(ntop, **{key: task[key]}), "NtopBuild" if kind == "ntop_build" else "NtopCheck", "request")
            payload = {k: v for k, v in ntop.items() if k not in ("v", "request_id")}
            with pytest.raises(ProtocolError):
                validate_request("study.submit", dict(request, task=dict(payload, kind=kind, **{key: task[key]})))


def test_preview_binds_confirmation_and_rejection(vectors, preview):
    task = vectors["export"]["task"]
    normal = {k: v for k, v in task.items() if k not in ("route", "research_handoff", "research_acknowledgment_sha256")}
    validate_request("study.submit", dict(vectors["export"], task=normal))
    for bad in (normal, dict(task, research_acknowledgment_sha256="0" * 64)):
        with pytest.raises(ProtocolError) as exc:
            validate_adjoint_export(bad, preview)
        assert exc.value.data["code"] == "study.research_ack_required"
    no_warning = dict(task)
    del no_warning["confirmed_warning_sha256"]
    with pytest.raises(ProtocolError):
        validate_adjoint_export(no_warning, preview)
    validate_adjoint_export(no_warning, dict(preview, states=dict(preview["states"], qc="pass"), warning_sha256=None))
    for patch in (dict(route="csv_v1"), dict(plan_sha256="0" * 64), dict(preview_token="0" * 64),
                  dict(warning_sha256="0" * 64), dict(research_acknowledgment_sha256=None),
                  dict(watermark=None), dict(export_allowed=False), dict(design=dict(preview["design"], eligible=True)),
                  dict(design=dict(preview["design"], reasons=[]))):
        with pytest.raises(ProtocolError):
            validate_adjoint_export(task, dict(preview, **patch))
    for patch in (dict(recompute="failed"), dict(comparison="no_gain"), dict(comparison="constraint_failed"),
                  dict(physical="failed"), dict(design="unverified"), dict(qc="unresolved"), dict(qc="not_run"),
                  dict(qc="fail"), dict(handoff="disabled"), dict(handoff="pending"), dict(handoff="unknown")):
        with pytest.raises(ProtocolError):
            validate_adjoint_export(task, dict(preview, states=dict(preview["states"], **patch)))
    formal = dict(preview, states=dict(preview["states"], design="eligible", handoff="ready"),
                  design=dict(status="eligible", eligible=True, reasons=[]))
    for field in ("watermark", "research_acknowledgment_sha256"):
        del formal[field]
    validate_adjoint_export(normal, formal)
    with pytest.raises(ProtocolError):
        validate_adjoint_export(task, formal)


@pytest.mark.parametrize("kind,expected", [
    ("quick", "5322d677f20255e7a33ecdab1fa3ee5ba0b6cd381e733427b9c7f9d60b798582"),
    ("parametric", "c7de7167064f2ee67a722c2c394dc5a39f33de11a976252d37bd4c279a2329be"),
    ("continuous", "dc3614fd8e9fd1713232780378ff64f8f82265f2cdf83b3b3ec2fc7221e0872c"),
])
def test_legacy_task_bytes(kind, expected):
    req = fixture(kind + "_request")
    validate_request("study.submit", req)
    assert digest(req["task"]) == expected
    with pytest.raises(ProtocolError):
        validate_request("study.submit", dict(req, task=dict(req["task"], adjoint={})))


def test_legacy_followups_keep_their_own_shapes(vectors):
    key = vectors["open_design"]["pick"]["key"]
    for task in (dict(kind="fine", key=key, recommendation_revision=None, fine_grid=None),
                 dict(kind="resume", ref=key["ref"])):
        req = dict(vectors["submit"], task=task)
        validate_request("study.submit", req)
        with pytest.raises(ProtocolError):
            validate_request("study.submit", dict(req, task=dict(task, adjoint={})))
    Catalog().validate("optimization.repeat", "args", dict(input_file="optimization-input.json", output_dir="out"))
