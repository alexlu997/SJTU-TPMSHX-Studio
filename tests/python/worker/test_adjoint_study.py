"""Exercise the desktop adjoint lifecycle with the real Worker and native solver."""

from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.job_store import publish
from tm1.applications.worker.study_protocol import (
    ADJOINT_DEFAULTS, ADJOINT_REPORT_FORMAT, research_acknowledgment_sha256, validate,
)
from tm1.applications.worker.study_security import digest, read
from tm1.applications.worker.study_store import StudyStore
from tm1.data_types.compute_config import PartialBCConfig, ZoneInputConfig
from tm1.file_io.output_lock import hold_lock

from .test_p2c_history_store import _wait_barrier, _worker_hook, desktop_worker
from .test_study import call, rejected, submit, view, wait

NO_BO = """
def forbid_bo(event, args):
    if event == 'import' and args[0].split('.')[0] in ('torch', 'botorch'):
        os._exit(86)
sys.addaudithook(forbid_bo)
"""


def task(**overrides):
    """Use the fixed-flow Layer B case with a nondefault domain and material."""
    from tm1.applications.optimization.adjoint_design import Settings, compute_config

    settings = Settings(grid=(6, 4, 4), shape=(2, 2, 2))
    cfg = compute_config(settings, np.repeat(settings.initial_mm, 8))
    base = replace(cfg, zones=ZoneInputConfig(),
                   geometry=replace(cfg.geometry, L_dom_m=.054, H_dom_m=.026, Lz_m=.024, k_s_W_mK=22.),
                   fluid_A=replace(cfg.fluid_A, mass_flow_kg_s=.004),
                   fluid_B=replace(cfg.fluid_B, mass_flow_kg_s=.06),
                   bc_A=PartialBCConfig(dir=0), bc_B=PartialBCConfig(dir=3))
    opts = dict(ADJOINT_DEFAULTS["adjoint"], steps=1, pressure_factor=[1.03, 1.03], branch_policy="one_sided")
    return dict(kind="adjoint", base=dict(revision=1, config=base.to_dict()), topology=settings.topology,
                field_spec=settings.spec, smoothness=settings.limits, adjoint=dict(opts, **overrides))


def attempt(root, snap):
    return root / "v1/studies" / snap["study_id"] / "attempts" / snap["attempt_id"]


def audited(client):
    deadline = monotonic() + 30
    while (item := call(client, "list", cursor=None, limit=1)["items"][0])["integrity"] == "unchecked":
        assert monotonic() < deadline
        sleep(.02)
    assert item["integrity"] == "valid"
    return item


def deny(client, request):
    return rejected(client, "submit", request_id=str(uuid4()), task=request)


def test_capability_projection_tracks_the_selected_native_library(monkeypatch):
    from tm1.applications.worker.study_api import adjoint_caps
    from tm1.cpp_interface import extensions

    service = SimpleNamespace(studies=SimpleNamespace(hx=True), host=dict(native_library="selected"))
    future = dict(interface_version=2, supports_cancel=True, dimensions=(2, 3),
                  fluids=("air", "water", "sco2", "co2"), energy_models=("integral_cp_T", "eos_h_TP"),
                  preconditioners=("frozen", "continuity_shift"))

    def query(path):
        assert path == "selected"
        return future

    monkeypatch.setattr(extensions, "adjoint_capabilities", query)
    caps = adjoint_caps(service)
    assert caps["enabled"] and caps["interface_version"] == 2
    for name in ("fluids", "energy_models", "preconditioners"):
        assert caps[name] == list(future[name])
    future["supports_cancel"] = False
    caps = adjoint_caps(service)
    assert not caps["enabled"] and not caps["research_handoff"]


@pytest.mark.parametrize("grid", [(4, 3, 2), (5, 3, 3), (7, 4, 3)])
def test_strict_knot_preserves_the_physical_error(tmp_path, grid):
    request = task(initial_mm=[7., .5], branch_policy="reject")
    request["base"]["config"]["solver"].update(Nx=grid[0], Ny=grid[1], Nz=grid[2])
    request["field_spec"].update(L_bounds=[6., 8.], t_bounds=[.405, .6])
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        failed = wait(client, submit(client, request), "failed")
        error = failed["error"]
        assert error["code"] == "nonsmooth" and "df_knot" in error["message_zh"]
        assert "严格拒绝" in error["message_zh"] and "单侧" in error["message_zh"]
        info = error["nonsmooth"]
        assert info["stage"] == "geometry" and info["affected_cells"] == np.prod(grid)
        assert info["jump"] > 0 and info["node_distance_mm"] == 0
        head = read(attempt(tmp_path, failed) / "out/trace/head.json")
        assert head["used_budget"] == 1 and head["entries"] == []
        request["adjoint"]["initial_mm"] = [7.25, .48]
        done = wait(client, submit(client, request))
        rows = call(client, "trace", ref=view(client, done)["ref"], after_seq=0, limit=2)["rows"]
        assert len(rows) == 2 and all(row["df_crossings"] == row["snap_changes"] == 0 for row in rows)


@pytest.mark.slow
def test_m3_desktop_defaults_reject_active_tie_then_explicit_one_sided_completes(tmp_path):
    from tests.python.optimization.test_adjoint_layer_b import sco2_case
    from tm1.applications.optimization.adjoint_design import Settings

    settings = Settings(grid=(12, 8, 8), shape=(4, 4, 4))
    base = replace(sco2_case(settings, fixed=True), zones=ZoneInputConfig())
    request = dict(kind="adjoint", topology="Gyroid", base=dict(revision=1, config=base.to_dict()),
                   **{k: ADJOINT_DEFAULTS[k] for k in ("field_spec", "smoothness", "adjoint")})
    assert request["adjoint"]["branch_policy"] == "reject"
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=_worker_hook(tmp_path, NO_BO)) as (client, _):
        failed = wait(client, submit(client, request), "failed")
        error = failed["error"]
        assert error["code"] == "nonsmooth" and "enthalpy_minmod" in error["message_zh"]
        info = error["nonsmooth"]
        assert info["side"] == "B" and info["stage"] == "enthalpy" and info["active_margin"] == 0
        assert abs(info["flux_kg_s"]) > info["roundoff_kg_s"] > 0
        assert read(attempt(tmp_path, failed) / "out/trace/head.json")["entries"] == []
        explicit = dict(request, adjoint=dict(request["adjoint"], branch_policy="one_sided"))
        done = wait(client, submit(client, explicit))
        result = read(attempt(tmp_path, done) / "out/optimization.json")
        assert [row["step"] for row in result["history"]] == [0, 1, 2, 3]
        assert all(row["df_side"] == "right" for row in result["history"])
        assert result["certification"]["states"]["recompute"] == "passed"
        assert result["certification"]["states"]["comparison"] == "improved"
        assert all(result["official"][role]["qualification"]["physical"]["passed"]
                   for role in ("baseline", "candidate"))


def test_real_pause_restart_and_official_roles(tmp_path):
    from tm1.solvers.adjoint import adjoint_capabilities

    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv:
    from tm1.applications.optimization.adjoint_study import Journal
    stage = Journal.stage
    def hold(self, event):
        stage(self, event)
        if event['stage'] == 'checkpoint':
            barrier()
    Journal.stage = hold
""")
    original = task()
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        caps = call(client, "caps")["adjoint"]
        assert all(caps[name] for name in ("enabled", "trace", "readonly_design", "certification",
                                           "research_handoff", "phase_v2"))
        native = adjoint_capabilities()
        assert caps["dimensions"] == [3] and caps["interface_version"] == native["interface_version"]
        assert caps["limits"]["adjoint_max_steps"] == 20 and caps["default_settings"] == ADJOINT_DEFAULTS
        for name in ("fluids", "energy_models", "preconditioners"):
            assert caps[name] == list(native[name])
        if caps["interface_version"] == 1:
            assert caps["fluids"] == ["air", "water"] and caps["energy_models"] == ["integral_cp_T"]
            assert caps["preconditioners"] == ["frozen"]
            bad = task()
            bad["base"]["config"]["fluid_A"].update(type="sco2", T_in_K=335., P_in_Pa=8e6)
            assert deny(client, bad) == "adjoint_unsupported"
        assert deny(client, dict(original, search={})) == "invalid"
        active = submit(client, original)
        job = active["job"]
        assert call(client, "submit", request_id=job["request_id"], task=original)["job"] == job
        release = _wait_barrier(tmp_path)
        try:
            live = call(client, "trace", job=job, after_seq=0, limit=1)
            assert set(live) == {"attempt_id", "last_committed_seq", "watermark", "rows", "has_more"}
            assert live["watermark"] == live["last_committed_seq"] == 1 and not live["has_more"]
            row = live["rows"][0]
            assert row["seq"] == 1 and row["step"] == 0 and row["source"] == "geometry_surrogate_v1"
            assert not row.keys() & {"controls_mm", "x", "key", "pick", "result_id", "diagnostics"}
            beat = call(client, "status", job=job)["progress"]
            assert row["df_side"] == "right" and len(row["sampled_sha256"]) == 64
            assert isinstance(row["branch_fingerprint"], str) and isinstance(row["active_fingerprint"], str)
            assert set(row["metrics"]) == {"Q_adv_A", "Q_adv_B", "dP_A", "dP_B", "T_out_A", "T_out_B"}
            assert beat["restart_count"] == 0 and beat["curvature_reset"] is False
            assert "percent" in beat and beat["stage_zh"] == beat["message_zh"]
            assert beat["job"] == job and beat["attempt_id"] == active["attempt_id"]
            assert beat["seq"] > 0 and beat["evaluations"] == 1 and "pause" in beat["supported_actions"]
            assert rejected(client, "trace", job=job, after_seq=2, limit=1) == "invalid"
            stopping = call(client, "control", job=job, action="pause")
            assert stopping["pause_requested"] and stopping["actions"] == ["cancel"]
        finally:
            release.touch()
        paused = wait(client, active, "paused")
        parent = view(client, paused)
        assert parent["can_resume"] and parent["rows"]["items"] == []
        assert parent["certification"]["states"]["recompute"] == "pending"
        assert call(client, "trace", ref=parent["ref"], after_seq=0, limit=1) == live
        root = attempt(tmp_path, paused)
        before = {f.relative_to(root): f.read_bytes() for f in root.rglob("*") if f.is_file()}

    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True, env=env) as (client, _):
        assert audited(client)["head"] == parent["ref"]
        resume = dict(kind="resume", ref=parent["ref"])
        done = wait(client, submit(client, resume))
        assert done["attempt_id"] != paused["attempt_id"] and done["revision"] == 4
        assert deny(client, resume) == "stale_revision"
        assert {f.relative_to(root): f.read_bytes() for f in root.rglob("*") if f.is_file()} == before
        opened = view(client, done)
        assert opened["selected_index"] == 1 and opened["front_order"] == [] and opened["points"] == []
        out = attempt(tmp_path, done) / "out"
        report = read(out / "optimization.json")
        assert report["format"] == ADJOINT_REPORT_FORMAT and "pareto_indices" not in report
        assert report["input_sha256"] == digest(read(out / "optimization-input.json"))
        assert read(attempt(tmp_path, done) / "evidence.json")["format"] == ADJOINT_REPORT_FORMAT
        cp = report["checkpoint"]
        initial = read(root / "out/optimization.json")["checkpoint"]
        assert cp["restart_count"] == 1 and cp["curvature_reset"] is True
        assert all(cp[k] == initial[k] for k in ("Q_ref", "limits", "multipliers", "penalty", "solver_policy"))
        assert cp["used_budget"] == 3 and report["budget"]["evaluations"] == 3
        assert report["certification"] == opened["certification"]
        assert report["certification"]["states"] == dict(recompute="passed", comparison="improved",
                                                         physical="passed", design="rejected", qc="not_run",
                                                         handoff="disabled")
        rows = []
        for after in range(3):
            page = call(client, "trace", ref=opened["ref"], after_seq=after, limit=1)
            assert page["watermark"] == 2 and page["has_more"] == (after == 0)
            rows.extend(page["rows"])
        assert rows == report["history"] and rows[:1] == live["rows"]
        assert [r["evaluation"] for r in rows] == [1, 3]
        assert [r["step"] for r in rows] == [0, 1] and digest(rows) == report["trace_sha256"]
        for i, role in enumerate(("baseline", "candidate")):
            row = opened["rows"]["items"][i]
            assert row["role"] == role and row["source"] == "official"
            assert not any(row["mark"][s] for s in ("formal_front", "coarse_front", "verified_front"))
            saved = report["official"][role]
            key = dict(ref=opened["ref"], index=i, row_sha256=saved["row_sha256"])
            assert row["key"] == key and key["row_sha256"] == digest({k: v for k, v in saved.items() if k != "row_sha256"})
            assert saved["control_sha256"] == rows[i]["control_sha256"] and len(saved["files"]) == 4
            d = call(client, "detail", key=key)
            assert d["choices"][0]["pick"] == dict(key=key, condition_id="base", grid="coarse", variant="field")
            assert not d["verify"]["enabled"] and d["metrics"][0]["result_id"] == saved["result_id"]
            assert deny(client, dict(kind="fine", key=key, recommendation_revision=None, fine_grid=None)) == "unsupported"
        assert deny(client, dict(kind="repeat", ref=opened["ref"])) == "unsupported"


def test_cancel_before_design_token_registration(tmp_path):
    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv:
    from tm1.applications.worker import study_api
    start = study_api.optimize
    def hold(task, source, out, context):
        register = context.set_design_cancel
        def delayed(token, **kwargs):
            if token is not None:
                barrier()
                deadline = time.monotonic() + 10
                while not context.control.cancel_check():
                    assert time.monotonic() < deadline
                    time.sleep(.01)
            register(token, **kwargs)
            if token is not None and token.is_set():
                (Path(__file__).parent / 'cancelled').touch()
        context.set_design_cancel = delayed
        return start(task, source, out, context)
    study_api.optimize = hold
""")
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        job = submit(client, task())["job"]
        release = _wait_barrier(tmp_path)
        try:
            snap = call(client, "control", job=job, action="cancel")
        finally:
            release.touch()
        cancelled = wait(client, snap, "cancelled")
        assert (tmp_path / "hooks/cancelled").is_file()
        assert not (attempt(tmp_path, cancelled) / "out").exists()


def test_cancel_wins_pending_pause(tmp_path):
    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv:
    from tm1.applications.worker import study_api
    seal = study_api.seal_attempt
    def hold(*args):
        value = seal(*args)
        barrier()
        return value
    study_api.seal_attempt = hold
""")
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        job = submit(client, task())["job"]
        call(client, "control", job=job, action="pause")
        release = _wait_barrier(tmp_path)
        try:
            snap = call(client, "control", job=job, action="cancel")
            assert snap["cancel_requested"] and not snap["actions"]
        finally:
            release.touch()
        cancelled = wait(client, snap, "cancelled")
        opened = view(client, cancelled)
        assert not opened["can_resume"] and opened["ref"] is None
        assert deny(client, dict(kind="resume", ref=opened["projection_ref"])) == "not_ready"
        assert read(attempt(tmp_path, cancelled) / "commit.json")["state"] == "cancelled"
        assert call(client, "caps")["owner"] == "idle"


def test_child_loss_charges_trial_and_recovers_prefix(tmp_path):
    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv and not (Path(__file__).parent / 'lost').exists():
    from tm1.applications.optimization.adjoint_study import Journal
    charge = Journal.charge
    def crash(self, count):
        charge(self, count)
        if count == 2:
            (Path(__file__).parent / 'lost').touch()
            os._exit(49)
    Journal.charge = crash
""")
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        lost = wait(client, submit(client, task()), "paused")
        parent = view(client, lost)
        assert lost["reason"] == parent["reason"] == "interrupted" and parent["can_resume"]
        checkpoint = read(attempt(tmp_path, lost) / "out/optimization.json")["checkpoint"]
        assert checkpoint["seq"] == 1 and checkpoint["used_budget"] == 2
        assert parent["last_committed_seq"] == 1 and not parent["rows"]["items"]
    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True, env=env, engine_commit="a"*40) as (client, _):
        assert audited(client)["head"] == parent["ref"]
        assert not view(client, lost)["can_resume"]
        assert deny(client, dict(kind="resume", ref=parent["ref"])) == "build_changed"
    with desktop_worker(tmp_path, f"{uuid4()}-3", hx=True, env=env) as (client, _):
        assert audited(client)["head"] == parent["ref"]
        done = wait(client, submit(client, dict(kind="resume", ref=parent["ref"])))
        report = read(attempt(tmp_path, done) / "out/optimization.json")
        assert [r["evaluation"] for r in report["history"]] == [1, 4]
        assert report["checkpoint"]["parent_hash"] == checkpoint["checkpoint_sha256"]


@pytest.mark.parametrize("corrupt", [False, True])
def test_cold_recovery_waits_for_the_writer_and_checks_the_prefix(tmp_path, corrupt):
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid, hx=True) as (client, _):
        job = submit(client, task())["job"]
        snap = wait(client, call(client, "control", job=job, action="pause"), "paused")

    # Replay the state before the terminal commit. Leave the next row outside the head.
    folder = attempt(tmp_path, snap)
    jobdir = tmp_path / "v1/runs" / sid / "jobs" / job["job_id"]
    requests = tmp_path / "v1/studies/_requests" / (job["request_id"] + ".json")
    manifest = folder.parents[1] / "manifest.json"
    publish(requests, dict(read(requests), state="running", settled=False, revision=1, result=None))
    publish(manifest, dict(read(manifest), state="submitted", revision=1, head=None, head_attempt_id=None, attempts=[]))
    (folder / "commit.json").unlink()
    (jobdir / "terminal.json").unlink()
    trace = folder / "out/trace"
    publish(trace / ("step_0001.json" if corrupt else "step_0002.json"), dict(seq=2))
    with ExitStack() as writer:
        writer.enter_context(hold_lock(jobdir / "child.lock"))
        with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True) as (client, _):
            assert call(client, "caps")["owner"] == "recovering"
            assert not (folder / "commit.json").exists()
            writer.close()
            assert call(client, "caps")["owner"] == "idle"
            recovered = call(client, "lookup", request_id=job["request_id"])
            assert recovered["state"] == ("interrupted" if corrupt else "paused")
            assert audited(client)["state"] == recovered["state"]
            opened = view(client, recovered)
            if corrupt:
                assert not opened["can_resume"] and opened["ref"] is None
            else:
                assert recovered["reason"] == "interrupted" and opened["can_resume"]
                assert opened["last_committed_seq"] == 1 and not (trace / "step_0002.json").exists()


def test_native_pause_preserves_the_trial_charge(tmp_path):
    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv:
    from tm1.applications.optimization.adjoint_study import Journal
    start = Journal.stage
    def hold(self, event):
        start(self, event)
        if self.trial:
            barrier()
            assert self.token._event.wait(10)
    Journal.stage = hold
""")
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        active = submit(client, task())
        release = _wait_barrier(tmp_path)
        try:
            live = call(client, "status", job=active["job"])
            assert live["progress"]["evaluations"] == 2 and live["progress"]["last_committed_seq"] == 1
            call(client, "control", job=active["job"], action="pause")
        finally:
            release.touch()
        paused = wait(client, active, "paused")
        cp = read(attempt(tmp_path, paused) / "out/optimization.json")["checkpoint"]
        assert cp["used_budget"] == 2 and cp["step"] == 0
        assert call(client, "control", job=active["job"], action="cancel")["state"] == "paused"


@pytest.mark.slow
def test_interrupted_official_restarts_both_roles_and_checks_geometry(tmp_path):
    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv and not (Path(__file__).parent / 'lost').exists():
    from tm1.applications.optimization.adjoint_study import Journal
    start = Journal.stage
    def crash(self, event):
        start(self, event)
        if event['stage'] == 'official_baseline' and event['percent'] == 100:
            (Path(__file__).parent / 'lost').touch()
            os._exit(49)
    Journal.stage = crash
""")
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        lost = wait(client, submit(client, task(qc="after_solve", max_evaluations=2)), "paused")
        assert lost["reason"] == "interrupted"
        assert not list((attempt(tmp_path, lost) / "out").rglob("*.h5"))
        assert not list(attempt(tmp_path, lost).glob(".out.staging-*"))
        assert view(client, lost)["rows"]["items"] == []
    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True, env=env) as (client, _):
        parent = audited(client)["head"]
        done = wait(client, submit(client, dict(kind="resume", ref=parent)))
        opened = view(client, done)
        assert opened["budget"]["used_budget"] == 2 and len(opened["rows"]["items"]) == 2
        states = opened["certification"]["states"]
        assert states["qc"] == "warn" and states["handoff"] == "research_only"
        pick = _pick(client, opened)
        ticket = call(client, "open_design", pick=pick)
        quality = call(client, "cached_quality", **_read_args(ticket))["quality"]
        assert quality["row_sha256"] == pick["key"]["row_sha256"] and quality["qc"]["coverage"] == "full_voxel"
        assert quality["qc_sha256"] == digest(quality["qc"])


def test_no_ascent_and_corrupt_parent(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True) as (client, _):
        done = wait(client, submit(client, task(pressure_factor=[1, 1])))
        opened = view(client, done)
        assert opened["termination"] == "no_feasible_ascent"
        assert opened["selected_index"] is None and not opened["rows"]["items"]
        assert opened["certification"]["states"]["comparison"] == "unavailable"
        assert not (attempt(tmp_path, done) / "out/official").exists()
        snap = submit(client, task())
        paused = wait(client, call(client, "control", job=snap["job"], action="pause"), "paused")
        ref = view(client, paused)["ref"]
        path = attempt(tmp_path, paused) / "out/trace/step_0001.json"
        path.write_text(json.dumps(dict(read(path), evaluation=7)), encoding="utf-8")
        assert rejected(client, "trace", ref=ref, after_seq=0, limit=1) == "evidence_invalid"
        bad = wait(client, submit(client, dict(kind="resume", ref=ref)), "failed")
        assert bad["error"]["code"] == "evidence_invalid"
        assert not (attempt(tmp_path, bad) / "out/optimization.json").exists()
        assert bad["result"]["item"]["head"]["attempt_id"] == paused["attempt_id"]


def test_failed_official_readback_never_publishes_half_a_pair(tmp_path):
    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv:
    from tm1.applications.optimization import adjoint_design as design
    official = design._official
    def fail(request, point, folder, **kwargs):
        row = official(request, point, folder, **kwargs)
        if folder.name == 'candidate':
            raise RuntimeError('injected candidate readback failure')
        return row
    design._official = fail
""")
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        failed = wait(client, submit(client, task()), "failed")
        folder = attempt(tmp_path, failed)
        assert not list(folder.rglob("*.h5")) and not list(folder.glob(".out.staging-*"))
        report = read(folder / "out/optimization.json")
        assert report["termination"] == "official_recompute_failed" and report["selected_index"] is None
        assert report["certification"]["states"]["recompute"] == "failed"
        assert all(role is None for role in report["official"].values())
        partial = view(client, failed)
        assert partial["ref"] is None and not partial["rows"]["items"] and not partial["can_resume"]


def _pick(client, opened, index=1):
    key = opened["rows"]["items"][index]["key"]
    return call(client, "detail", key=key)["choices"][0]["pick"]


def _read_args(ticket):
    return dict(study_token=ticket["study_token"], pick=ticket["pick"], config_sha256=ticket["config_sha256"],
                expected_result_id=ticket["result_id"])


def test_read_ticket_while_busy_and_locked_load(tmp_path):
    env = _worker_hook(tmp_path, NO_BO + """
if '--job-child' in sys.argv and (Path(__file__).parent / 'arm').exists():
    from tm1.applications.optimization.adjoint_study import Journal
    start = Journal.charge
    def hold(self, count):
        start(self, count)
        barrier()
    Journal.charge = hold
""")
    original = task(steps=2)
    with desktop_worker(tmp_path, f"{uuid4()}-1", hx=True, env=env) as (client, _):
        done = wait(client, submit(client, original))
        opened = view(client, done)
        pick, baseline = _pick(client, opened), _pick(client, opened, 0)
        assert opened["last_committed_seq"] == 3 and opened["rows"]["items"][1]["source_step"] == 2
        assert pick["key"]["index"] == 1
        assert call(client, "trace", job=done["job"], after_seq=2, limit=64)["rows"][0]["step"] == 2
        (tmp_path / "hooks/arm").touch()
        active = submit(client, task())
        release = _wait_barrier(tmp_path)
        try:
            ticket = call(client, "open_design", pick=pick)
            validate(ticket, "DesignTicket", "ticket")
            assert ticket["pick"] == pick and all(ticket["read_capabilities"].values())
            assert call(client, "caps")["active"] == active["job"]
            assert not list(tmp_path.rglob("locked.json"))
            args = _read_args(ticket)
            assert call(client, "cached_quality", **args)["quality"] is None
            data = call(client, "export_field_group", **args, group="pressure")
            assert data["available"] and data["result_id"] == ticket["result_id"]
            assert client.call("result.release_block", dict(resource_id=data["descriptor"]["resource_id"]))["released"]
            for patch in (dict(pick=baseline), dict(config_sha256="a"*64), dict(expected_result_id=str(uuid4()))):
                assert rejected(client, "cached_quality", **dict(args, **patch)) == "stale_source"
            assert rejected(client, "export_paraview", **args, request_id=str(uuid4()),
                            options=dict(format="vtr", compression="none", fields=["Ta"])) == "stale_source"
            call(client, "open_design", pick=baseline)
            current = call(client, "open_design", pick=pick)
            assert rejected(client, "cached_quality", **args) == "stale_source"
            call(client, "control", job=active["job"], action="cancel")
        finally:
            release.touch()
        wait(client, active, "cancelled")
        assert deny(client, dict(kind="export", preview_token=current["study_token"], plan_sha256="0"*64)) == "stale_source"
        assert not list(tmp_path.rglob("locked.json"))
        loaded = wait(client, submit(client, dict(kind="load", pick=pick, base=original["base"])))["result"]["value"]
        assert loaded["mode"] == "locked" and loaded["study_token"] != current["study_token"]
        assert len(list(tmp_path.rglob("locked.json"))) == 1
        assert call(client, "cached_quality", **_read_args(current))["result_id"] == loaded["result_id"]
        result = attempt(tmp_path, done) / "out/official/candidate/metrics.json"
        result.write_bytes(result.read_bytes() + b" ")
        assert rejected(client, "cached_quality", **_read_args(current)) == "evidence_invalid"


def test_expiry_release_and_generation():
    store = StudyStore.__new__(StudyStore)
    store.sid, store.generation = "session", "generation"
    store.bindings, store.checks, store.previews, store.locked = {}, {}, {}, None
    now = datetime.now(timezone.utc)
    entry = dict(expires=now + timedelta(minutes=1), session=store.sid, generation=store.generation)
    store.read_tickets = dict(active=entry, previous=dict(entry, generation="previous"),
                              expired=dict(entry, expires=now), foreign=dict(entry, session="other"))
    for token in ("previous", "expired", "foreign"):
        with pytest.raises(ProtocolError):
            store._read_ticket(token)
    store.expire_previews()
    assert "expired" not in store.read_tickets
    assert store.release_read_ticket("active") and not store.release_read_ticket("active")
    with pytest.raises(ProtocolError):
        store._read_ticket("active")


def test_research_consent_is_offline_and_bound_to_the_plan(tmp_path, monkeypatch):
    from tests.python.core.test_ntop_remote import assert_research_bundle_offline
    from tm1.applications.ntop.bridge import verify_sealed_v2_bundle

    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid, hx=True, env=_worker_hook(tmp_path, NO_BO)) as (client, _):
        done = wait(client, submit(client, task()))
        opened = view(client, done)
        sample = dict(route="phase_v2", counts=[9, 5, 5], sampling="boundaries")
        source = dict(kind="candidate", pick=_pick(client, opened))
        preview = dict(kind="preview", source=source, sample=sample)
        csv = dict(counts=[3]*3, sampling="boundaries", extrusion_depth_mm=None)
        assert deny(client, dict(preview, sample=csv)) == "unsupported"
        result = wait(client, submit(client, preview))["result"]["value"]
        assert result["export_allowed"] and result["states"]["handoff"] == "research_only"
        assert result["states"]["qc"] == "warn" and result["watermark"] == "research_unqualified"
        assert result["design"]["reasons"] == opened["certification"]["design"]["reasons"]
        plan = result["plan_sha256"]
        consent, warning = result["research_acknowledgment_sha256"], result["warning_sha256"]
        assert consent == research_acknowledgment_sha256(plan) and warning and consent != warning
        token = dict(preview_token=result["preview_token"], plan_sha256=plan)
        plain = dict(kind="export", **token, confirmed_warning_sha256=warning)
        assert deny(client, plain) == "research_ack_required"
        research = dict(plain, route="phase_v2", research_handoff=True)
        assert deny(client, research) == "research_ack_required"
        assert deny(client, dict(research, research_acknowledgment_sha256=warning)) == "research_ack_required"
        export = dict(research, research_acknowledgment_sha256=consent)
        assert deny(client, dict(export, confirmed_warning_sha256=consent)) == "research_ack_required"
        assert deny(client, dict(export, confirmed_warning_sha256="0"*64)) == "invalid"
        remote = dict(**token, mode="remote", profile_id=str(uuid4()), target=dict(stage="phase_ntop"))
        assert deny(client, dict(remote, kind="ntop_check")) == "handoff_disabled"
        assert deny(client, dict(remote, kind="ntop_build", check_id=str(uuid4()), execution_sha256="1"*64,
                                 confirmed_transfer_sha256="2"*64, confirmed_warning_sha256=warning)) == "handoff_disabled"
        staged = wait(client, submit(client, export), "publishing")
        folder = tmp_path / "v1/tmp" / sid / staged["job"]["request_id"] / "out"
        files = staged["staged"]["files"]
        assert len(files) == 14
        bundle = verify_sealed_v2_bundle(folder, expected_provenance_sha256=files[-1]["sha256"])
        for name in ("mapping", "provenance"):
            doc = bundle[name]
            assert doc["watermark"] == "research_unqualified" and doc["plan_sha256"] == plan
            assert doc["states"] == result["states"] and doc["design"] == result["design"]
            assert doc["certification"]["design_by_role"] == opened["certification"]["design_by_role"]
            assert "calibration_transfer" in doc["design"]["reasons"] and doc["disclaimer_zh"]
        assert_research_bundle_offline(folder, tmp_path, monkeypatch)
        ack = dict(v=1, job=staged["job"], outcome="published", plan_sha256=plan, provenance_sha256=files[-1]["sha256"])
        assert client.call("study.publish_ack", dict(request=ack))["settled"]
        assert deny(client, export) == "stale_source"
        assert view(client, done)["certification"]["states"]["qc"] == "not_run"
