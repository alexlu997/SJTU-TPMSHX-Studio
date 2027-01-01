"""Check desktop execution, archive replay and policy separation across sessions."""

from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from .client import HELLO, ROOT
from .test_p2c_history_store import desktop_worker
from .test_desktop_hx_matrix import cfg
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.case_config import decode_archived, normalize_draft, require_executable


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
@pytest.mark.parametrize("pause", [False, True])
def test_hx_history_cross_checkout(tmp_path, monkeypatch, newline, pause):
    from .test_p2c_history_store import _hx_terminal
    from tests.python.solver.test_desktop_hx_replay import resource_copy
    from tm1.applications.worker.history_store import HistoryStore, compare_build_fingerprints, _digest
    from tm1.applications.worker.report_facts import report_facts
    from tm1.preprocess import desktop_hx

    workspace = tmp_path / "workspace"
    stamp = resource_copy(tmp_path, monkeypatch, newline)
    with monkeypatch.context() as old:
        old.setattr(desktop_hx, "resources_sha256", lambda: stamp)
        with _hx_terminal(workspace, pause=pause) as (service, job, request):
            service.history.on_job_settled(job)
            build = service.history.build_fingerprint
            path = job.directory / "history.json"
            before = path.read_bytes()
            assert json.loads(before)["terminal_summary"]["state"] == job.state
    other = resource_copy(tmp_path, monkeypatch, b"\r\n" if newline == b"\n" else b"\n")
    current = dict(build, resources_sha256=other)
    current["digest"] = _digest({k: v for k, v in current.items() if k != "digest"})
    assert not compare_build_fingerprints(build, current)
    assert compare_build_fingerprints(dict(build, resources_sha256="1" * 64), current) == ["resources_sha256"]
    store = HistoryStore(workspace, f"{uuid4()}-2", current, hx=True)
    try:
        row, = store.list_entries(visibility="visible")["items"]
        assert row["same_build"] and not row["read_only"]
        restarted = SimpleNamespace(store=SimpleNamespace(find=lambda _: None))
        reply = store.submit(restarted, **request)
        assert not reply["created"] and reply["job"]["job_id"] == job.job_id
        forged = dict(request["physics"], evidence_sha256="0" * 64)
        with pytest.raises(ProtocolError):
            store.submit(restarted, **dict(request, physics=forged))
        if stamp != desktop_hx.resources_sha256():
            with pytest.raises(ProtocolError, match="预检"):
                store.submit(restarted, **dict(request, request_id=str(uuid4())))
        key = dict(job_id=job.job_id, row_version=row["row_version"])
        if pause:
            assert store.resume_check(**key)["allowed"]
        else:
            opened = store.open_result(**key)
            facts = report_facts(SimpleNamespace(history=store), **key)
            assert facts["calibration_evidence"] == opened["calibration_evidence"]
            assert facts["calibration_evidence"]["resources_sha256"] == stamp
            assert row["calibration_summary"] == facts["calibration_evidence"]["overall"]
        assert path.read_bytes() == before
        model = desktop_hx._RESOURCES / "sco2_effective_nu.json"
        model.write_bytes(model.read_bytes().replace(b"4.1064", b"4.1065"))
        with pytest.raises(ProtocolError):
            store.submit(restarted, **request)
        if pause:
            assert "resources_sha256" in store.resume_check(**key)["mismatches"]
        else:
            with pytest.raises(ProtocolError):
                store.open_result(**key)
            with pytest.raises(ProtocolError):
                report_facts(SimpleNamespace(history=store), **key)
    finally:
        store.close()


def templates():
    return json.loads((ROOT / "tests/python/worker/fixtures/templates_ff8fecfe.json").read_text("utf-8"))


def test_four_templates_and_controls():
    new = json.loads((ROOT / "desktop/fixtures/templates.json").read_text("utf-8"))
    for old, current in zip(templates(), new, strict=True):
        archived = decode_archived(old["config"])[0].to_dict()
        assert archived == old["config"]
        draft = normalize_draft(archived)
        assert draft["config"] == current["config"] and draft["migration"]
        assert {k for k in archived if archived[k] != current["config"][k]} <= {
            "flags", "extrap", "df_mode", "sco2_nu"}
        with pytest.raises(ProtocolError):
            require_executable(archived)
    config = cfg(a="co2", f="sco2", layout="XYZ").to_dict()
    assert require_executable(config)[0].to_dict() == config
    for section, key, value in (("flags", "desktop_hx_v1", False), ("sco2_nu", "alpha_G", 1.),
                                ("zones", "extra", 1), ("extrap", "allow", False)):
        bad = deepcopy(config)
        bad[section][key] = value
        for decode in (normalize_draft, require_executable, decode_archived):
            with pytest.raises(ProtocolError):
                decode(bad)


def test_legacy_replay_and_hx_submission(tmp_path):
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid) as (client, _):
        hello = client.call("protocol.hello", HELLO)
        assert "desktop_physics" not in hello
        config = templates()[0]["config"]
        args = dict(kind="full", config=config, resolved=config, request_id=str(uuid4()),
                    source=dict(kind="file", label="old.json"))
        job = client.call("history.submit", args)["job"]
        assert client.wait_state(job["job_id"], {"completed", "failed"})["state"] == "completed"
        row, = client.call("history.list", {"visibility":"visible"})["items"]
        key = dict(job_id=row["job_id"], row_version=row["row_version"])
        facts = client.call("history.report_facts", key)
        client.call("sys.shutdown", {})
    def hashes():
        return {p: sha256(p.read_bytes()).hexdigest() for p in (tmp_path / "v1/runs" / sid).rglob("*")
                if p.is_file() and p.name in ("history.json", "results.h5", "metrics.json", "job.json")}
    before = hashes()
    assert len(before) == 4
    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True) as (client, _):
        hello = client.call("protocol.hello", HELLO)
        assert hello["desktop_physics"] == "hx-v1" and hello["phase_v2"]
        assert client.call("history.report_facts", key) == facts
        saved = client.call("history.parameters", key)
        assert saved["config"] == config and saved["read_only"]
        source = dict(kind="history", label="历史副本", number=saved["number"],
                      job_id=saved["job_id"], config_sha256=saved["config_sha256"])
        assert client.call("history.open", key)["item"]["physics_label"] == "历史原口径 · cfd_smooth"
        assert "error" in client.response(client.send("history.submit", args))
        doc = client.call("case.normalize_config", dict(config=config))
        new = doc["config"]
        new["geometry"]["Lz_m"] = .05
        new["fluid_A"]["mass_flow_kg_s"] = .01
        flows = client.call("case.resolve_inlet_flow", dict(config=new))
        resolved = deepcopy(new)
        resolved["fluid_A"]["u_mps"] = flows["u_A_mps"]
        flight = client.call("case.preflight", dict(config=resolved))
        evidence = flight["calibration_evidence"]
        assert evidence["stage"] == "prepared"
        grid = client.call("case.preview_grid", dict(config=new))
        args.update(config=new, resolved=resolved, source=source, request_id=str(uuid4()),
                    grid_summary=dict(actual_shape=grid["actual_shape"]),
                    physics=dict(revision=4, resources_sha256=doc["resources_sha256"],
                                 evidence_sha256=evidence["overall"]["evidence_sha256"]))
        for change in (dict(source=dict(source, config_sha256="1"*64)),
                       dict(source=dict(kind="history", label="旧档", number=saved["number"])), dict(resolved=new), dict(physics=dict(args["physics"], revision=False)),
                       dict(physics=dict(args["physics"], evidence_sha256="0"*64))):
            assert "error" in client.response(client.send("history.submit", args | change))
        jid = client.call("history.submit", args)["job"]["job_id"]
        job = client.wait_state(jid, {"completed", "failed"})
        assert job["state"] == "completed", job
        row = client.call("history.list", {"visibility":"visible"})["items"][0]
        key = dict(job_id=jid, row_version=row["row_version"])
        result = client.call("history.report_facts", key)
        sealed = result["calibration_evidence"]
        assert client.call("job.status", dict(job_id=jid))["calibration_evidence"] == sealed
        assert sealed["stage"] == "solved" and sealed["overall"] == row["calibration_summary"]
        assert client.call("history.open", key)["calibration_evidence"] == sealed
        client.call("sys.shutdown", {})
    assert before == hashes()


def test_legacy_co2_displays_original_fixed_corrections(tmp_path):
    from tm1.file_io.result_io import load_result_header

    config = templates()[1]["config"]
    base = cfg(a="co2", f="co2", layout="", delta=0).to_dict()
    for k in ("geometry", "fluid_A", "fluid_B", "bc_A", "bc_B", "solver"):
        config[k] = base[k]
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        client.call("protocol.hello", HELLO)
        args = dict(kind="full", config=config, resolved=config, request_id=str(uuid4()),
                    source=dict(kind="file", label="co2.json"))
        job = client.call("history.submit", args)["job"]
        assert client.wait_state(job["job_id"], {"completed", "failed"})["state"] == "completed"
        row, = client.call("history.list", {"visibility": "visible"})["items"]
        key = dict(job_id=row["job_id"], row_version=row["row_version"])
        facts = client.call("history.report_facts", key)
        client.call("sys.shutdown", {})
    result = next(tmp_path.rglob("results.h5"))
    original = sha256(result.read_bytes()).digest()
    metadata = load_result_header(result, include_model_parameters=False).metadata
    with desktop_worker(tmp_path, f"{uuid4()}-2", hx=True) as (client, _):
        client.call("protocol.hello", HELLO)
        assert client.call("history.report_facts", key) == facts
        item = client.call("history.open", key)["item"]
        note = item["legacy_co2"]
        assert note["verified"] and note["sides"] == ["A", "B"] and item["read_only"]
        for k in ("scale_K", "scale_F", "pressure_multiplier", "nu_multiplier", "nu_floor_multiplier"):
            assert note[k] == metadata["model_metadata"]["co2"][k]
        assert note["scale_K"] == metadata["parameters"]["df_application"]["A"]["scale_K"] != 1
        client.call("sys.shutdown", {})
    assert sha256(result.read_bytes()).digest() == original


def test_s3_06_thread_index_rejects_forged_measured_records():
    from copy import deepcopy
    from tm1.applications.worker.thread_index import _check_calibration
    from tm1.preprocess.desktop_hx import measurement_index_available

    assert not measurement_index_available()
    base_side = dict(
        fluid="air", measured_match=False, campaign_record_id=None, resolved_u_mps=1.0,
        source_fluid="air",
        drag=dict(mode="experimental", pressure_multiplier_applied=False, sK=1.0, sF_mode="scalar"),
        thermal=dict(mode="correlation"),
        reasons=[dict(side="A", code="measurement_unverified", target="measurement")],
    )
    valid = dict(
        version="CalibrationEvidence/v1", policy_id="desktop_hx_v1", stage="solved",
        resources_sha256="a" * 64, config_sha256="b" * 64,
        overall=dict(
            status="extrapolated", evidence_sha256="c" * 64,
            reasons=[
                dict(side="A", code="measurement_unverified", target="measurement"),
                dict(side="B", code="measurement_unverified", target="measurement"),
            ],
        ),
        sides=dict(
            A=base_side,
            B={**base_side, "reasons": [dict(side="B", code="measurement_unverified", target="measurement")]},
        ),
    )
    _check_calibration(valid, "solved")
    for fake_id in ("", "   ", "NO-SUCH-CAMPAIGN", "synthetic-indexed", None):
        forged = deepcopy(valid)
        forged["overall"]["status"] = "measured"
        forged["overall"]["reasons"] = []
        for s in ("A", "B"):
            forged["sides"][s].update(measured_match=True, campaign_record_id=fake_id, reasons=[])
        with pytest.raises(ValueError):
            _check_calibration(forged, "solved")
    mixed = deepcopy(valid)
    mixed["sides"]["A"]["measured_match"] = True
    with pytest.raises(ValueError):
        _check_calibration(mixed, "solved")
    stray_id = deepcopy(valid)
    stray_id["sides"]["A"]["campaign_record_id"] = "NO-SUCH-CAMPAIGN"
    with pytest.raises(ValueError):
        _check_calibration(stray_id, "solved")

    # R2-P2-03: _verify_seal also rejects side measured_match=True or stray campaign_record_id even with recomputed hash.
    from tm1.preprocess.desktop_hx import _digest, _verify_seal, resources_sha256

    seal_base = dict(
        version="CalibrationEvidence/v1", policy_id="desktop_hx_v1",
        formula_version="hx-ratio-inertia-v1", geometry_model="normalized-porosity-coarea-192-512-tent10-v1",
        resources_sha256=resources_sha256(),
        overall=dict(status="extrapolated", reasons=[]),
        sides=dict(A=dict(measured_match=False, campaign_record_id=None), B=dict(measured_match=False, campaign_record_id=None)),
    )
    ok_rec = deepcopy(seal_base)
    ok_rec["overall"]["evidence_sha256"] = _digest(seal_base)
    _verify_seal(ok_rec)
    for patch in (dict(measured_match=True), dict(campaign_record_id="FAKE-ID")):
        bad = deepcopy(seal_base)
        bad["sides"]["A"].update(patch)
        signed = deepcopy(bad)
        signed["overall"]["evidence_sha256"] = _digest(bad)
        with pytest.raises(ValueError):
            _verify_seal(signed)
