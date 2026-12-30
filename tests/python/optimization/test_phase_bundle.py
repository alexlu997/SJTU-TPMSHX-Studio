"""Check Route 2 bytes, independent source evidence and standalone CSV archives."""

from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tm1.applications.optimization import ntop_mapping as desktop
from tm1.applications.optimization import phase_bundle as phase
from tm1.applications.optimization.export_ntop_csv import export_standalone_csv_bundle, export_study_design
from tm1.applications.protocol.framing import ProtocolError
from tm1.data_types.compute_config import ComputeConfig
from tm1.physical_models.tpms_phase import cancel_flag
from tests.python.optimization.test_ntop_mapping import _phase_source


UTC = "2026-01-02T03:04:05.006000Z"


class _Clock(datetime):
    @classmethod
    def now(cls, tz):
        return datetime.fromisoformat(UTC)


def _digest(value):
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _file(path):
    data = path.read_bytes()
    return dict(name=path.name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


# Frozen at 5fe2ce80 on Windows x64. Each pair covers the entire preview
# and the ordered (name, byte count, SHA-256) records of all 14 or 15 files.
_GOLDEN = [
    ({}, "8b14410e832859116438b8e088f22e7690fc7f2c25a637dfceb57ea6b5f04b5c",
     "5d18a405c0d1759019e5fd3fa38297cafe40ebb7119c6b3462b51b9a8b323c75"),
    (dict(dim=2), "3db2ef47eb81e370c9f83efc3b21ac454789b950a9510b264347ffd366873734",
     "b9feb57bc4c0cf2432af276e13354f625e6d4f2a17121049526f91080090f4ac"),
    (dict(topology="Diamond"), "c57242e7b52159c409aaa5fa1e853c4743235e7d3a4f6932d9b1d4024b19cc16",
     "09890856819479ec55818e720731b35842d2906b6f49927f7d64def1837ee203"),
    (dict(varied=True), "95059bef8c0a76f92473b551d4405f3c0fd8e747b97e61c501e6e03bdf11c526",
     "a027ae285873ddc349d03a0f96c941a5fb30bb22361fa048c6dfeb8acddb7796"),
    (dict(implicit=[97] * 3), "9d9ebdc0328909f643c7b0234f1b5628229eef434a1945f733730a5d317acdb6",
     "639511e20b6829bae7623cfc4c7851f70be7be702bcdfcd6a9775a3b24e7ec7e"),
]


def _inputs(args):
    cfg, task, accepted, source, _, _ = args
    sample = task["sample"]
    dim, domain, depth = phase.domain(cfg, sample.get("extrusion_depth_mm"))
    path = source / "quick_design.json"
    report = json.loads(path.read_bytes())
    stamp = dict(
        source=task["source"], config_sha256=_digest(cfg), result_sha256=None, metrics_sha256=None,
        case_id=None, result_id=None, integrity="screening_verified", converged=None, check="pending",
        track="test", warnings_zh=["筛选构型，未做三维复核。开孔由选定模板生成。"],
        source_sha256=_file(path)["sha256"],
    )
    hashes = dict(parent_sha256=None, frozen_sha256=None, case_yaml_sha256=None,
                  case_payload_sha256=None, batch_sha256=None, fine_record_sha256=None)
    return dict(cfg=cfg, fc=phase.field(cfg), dim=dim, domain=domain, depth=depth, sample=sample,
                stamp=stamp, fmt=report["format"], accepted=accepted, hashes=hashes, report=report)


@pytest.mark.parametrize("desktop_workers", [1, 2])
@pytest.mark.parametrize("options,preview_hash,files_hash", _GOLDEN,
                         ids=["uniform", "extruded", "diamond", "graded", "implicit"])
def test_fixed_utc_desktop_and_core(tmp_path, monkeypatch, desktop_workers, options, preview_hash, files_hash):
    args = _phase_source(tmp_path, **options)
    inputs = _inputs(args)
    original_stamp = deepcopy(inputs["stamp"])
    old = desktop.plan(*args, workers=desktop_workers)
    new = phase.build_phase_plan(**inputs, workers=3 - desktop_workers)
    assert (old.preview, old.mapping, old.provenance) == (new.preview, new.mapping, new.provenance)
    assert inputs["stamp"] == original_stamp
    for doc, key in ((new.preview, "stamp"), (new.mapping, "source"), (new.provenance, "source")):
        assert doc[key]["warnings_zh"] is doc["warnings_zh"]
    assert new.preview["warnings_zh"] is not new.mapping["warnings_zh"]
    assert new.preview["warning_sha256"] == _digest([new.preview["plan_sha256"], new.preview["warnings_zh"]])

    first, second = tmp_path / "desktop", tmp_path / "core"
    confirmation = new.preview["warning_sha256"]
    with monkeypatch.context() as patch:
        patch.setattr(phase, "datetime", _Clock)
        receipt = desktop.write_package(old, first, confirmed_warning_sha256=confirmation)
    other = phase.write_phase_bundle(new, second, confirmed_warning_sha256=confirmation, created_utc=UTC)
    files = receipt["files"]
    assert other == dict(receipt, provenance_sha256=files[-1]["sha256"])
    names = phase.V2_IMPLICIT_NAMES if "implicit" in options else phase.V2_NAMES
    assert files == [_file(first / name) for name in names]
    assert new.mapping["content_sha256"] == _digest(files[:-2])
    for name in names:
        assert (first / name).read_bytes() == (second / name).read_bytes()
    if sys.platform == "win32":
        # OpenBLAS changes the last digits of graded formula probes. Both
        # reference pairs come from the unmodified desktop exporter.
        actual = (_digest(new.preview), _digest(files))
        if options.get("varied") and os.environ.get("OPENBLAS_NUM_THREADS") != "1":
            assert actual in {
                (preview_hash, files_hash),
                ("5611d477b2c4257da52d611c047a15582e0ecb9d73d9f3654fd77765d6e3b6fe",
                 "8a25a4b8c8a9a05ea0ecd8be6444a6edf2651025dcab804069e0526446f8e618"),
            }
        else:
            assert actual == (preview_hash, files_hash)


@pytest.mark.parametrize("workers", [1, 2])
def test_implicit_45_denied(tmp_path, workers):
    args = _phase_source(tmp_path, implicit=[45] * 3)
    first = desktop.plan(*args, workers=workers)
    second = phase.build_phase_plan(**_inputs(args), workers=workers)
    assert first.preview == second.preview
    assert not second.preview["export_allowed"] and not second.preview["implicit"]["eligible"]
    with pytest.raises(ProtocolError) as error:
        desktop.write_package(first, tmp_path / "folder")
    assert error.value.data["code"] == "study.evidence_invalid"
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.write_phase_bundle(second, tmp_path / "folder")
    assert not (tmp_path / "folder").exists()


def _write(plan, folder, **kwargs):
    return phase.write_phase_bundle(
        plan, folder, confirmed_warning_sha256=plan.preview["warning_sha256"], **kwargs
    )


def test_real_clock_only_changes_provenance(tmp_path):
    inputs = _inputs(_phase_source(tmp_path, dim=2))
    plan = phase.build_phase_plan(**inputs)
    again = phase.build_phase_plan(**inputs)
    assert plan.preview == again.preview
    assert plan.preview["warnings_zh"] is not again.preview["warnings_zh"]
    first, second = tmp_path / "first", tmp_path / "second"
    before, after = _write(plan, first), _write(again, second)
    assert before["plan_sha256"] == after["plan_sha256"]
    assert before["files"][:-1] == after["files"][:-1]
    assert [n for n in phase.V2_NAMES if (first / n).read_bytes() != (second / n).read_bytes()] == [
        "provenance.json"
    ]
    document = json.loads((first / "provenance.json").read_bytes())
    assert "created_utc" not in plan.provenance
    assert before["provenance_sha256"] == _file(first / "provenance.json")["sha256"]
    assert _write(plan, tmp_path / "retry", created_utc=document["created_utc"]) == before
    assert phase.verify_phase_bundle(first, plan=again, expected_files=before["files"]) == before["files"]
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.verify_phase_bundle(second, plan=plan, expected_files=before["files"])
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.verify_phase_bundle(first, plan=plan, expected_created_utc=UTC)
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        _write(plan, tmp_path / "bad-utc", created_utc="2026-01-02T03:04:05Z")
    assert not (tmp_path / "bad-utc").exists()


def test_config_is_qc_only_even_with_a_valid_geometry_and_confirmation(tmp_path):
    cfg, task, *_ = _phase_source(tmp_path, dim=2)
    sample = task["sample"]
    build = phase.build_standalone_phase_plan
    preview = build(cfg, sample=sample, source_kind="config", source_hashes={})
    stamp = preview.preview["stamp"]
    assert stamp["source_kind"] == "config" and stamp["integrity"] == "config_only"
    assert stamp["config_sha256"] == stamp["source_sha256"] == _digest(cfg)
    assert "study_id" not in phase.compact(preview.provenance)
    assert preview.preview["qc"]["export_allowed"] and preview.preview["checks"]["geometry"]
    assert not preview.preview["export_allowed"] and not preview.preview["checks"]["source"]
    assert preview.preview["warnings_zh"][1].startswith("二维来源")
    for override in (False, True):
        preview.preview["export_allowed"] = override
        with pytest.raises(phase.BundleError, match="evidence_invalid"):
            _write(preview, tmp_path / "no")
    assert not (tmp_path / "no").exists()

    for kind, hashes in (("config", {"result_sha256": "0" * 64}), ("run", {}), ("design", {}),
                         ("config", {"config_sha256": "bad"}), ("other", {})):
        with pytest.raises(phase.BundleError):
            build(cfg, sample=sample, source_kind=kind, source_hashes=hashes)
    for change in (dict(route="csv_v1"), dict(counts=[True, 2, 2]), dict(counts=[101] * 3),
                   dict(sampling="cell_centres"), dict(extrusion_depth_mm=None)):
        with pytest.raises(phase.BundleError):
            build(cfg, sample=dict(sample, **change), source_kind="config", source_hashes={})


def test_standalone_imports_and_qc_need_no_worker(tmp_path):
    cfg, task, *_ = _phase_source(tmp_path)
    code = """
import json, sys
sys.modules["tm1.applications.worker"] = None
from tm1.applications.optimization.phase_bundle import build_standalone_phase_plan
from tm1.applications.optimization.export_ntop_csv import export_standalone_csv_bundle
config, sample = json.load(sys.stdin)
plan = build_standalone_phase_plan(config, sample=sample, source_kind="config", source_hashes={})
assert plan.preview["qc"]["export_allowed"] and not plan.preview["export_allowed"]
assert "tm1.applications.optimization.ntop_mapping" not in sys.modules
"""
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code],
                   input=json.dumps([cfg, task["sample"]]).encode(), check=True)


def test_real_archive_verification_and_warning_gate(tmp_path):
    from tm1.applications.ntop.bridge import verify_sealed_v2_bundle
    from tm1.compute import compute
    from tm1.file_io.case_io import save_case
    from tm1.file_io.metrics_io import save_metrics
    from tm1.file_io.result_io import save_result
    from tm1.run_control.module_ports import RunControl

    cfg, task, *_ = _phase_source(tmp_path, varied=True)
    cfg["zones"]["config"].update(L_bounds=[4.0, 8.0], t_bounds=[0.3, 0.6])
    cfg["solver"].update(Nx=5, Ny=4, Nz=3)
    config = ComputeConfig.from_dict(cfg)
    case, result, metrics = compute(
        config, control=RunControl(native_library=os.getenv("TPMSHX_SOLVER_EXTENSION"))
    )
    save_case(case, tmp_path / "case.yaml")
    save_result(result, tmp_path / "results.h5")
    save_metrics(metrics, tmp_path / "metrics.json")
    archive = dict(directory=tmp_path, case_dir=tmp_path, case_id=result.case_id, result_id=result.result_id)
    hashes = dict(config_sha256=_digest(config.to_dict()),
                  result_sha256=_file(tmp_path / "results.h5")["sha256"],
                  metrics_sha256=_file(tmp_path / "metrics.json")["sha256"])
    kwargs = dict(sample=task["sample"], source_kind="run", source_hashes=hashes,
                  accepted=dict(archive=archive))
    plan = phase.build_standalone_phase_plan(config, **kwargs)
    stamp = plan.preview["stamp"]
    assert stamp["source_kind"] == "run" and stamp["integrity"] == "result_verified"
    assert stamp["result_id"] == result.result_id and stamp["case_id"] == case.case_id
    assert stamp["result_sha256"] == hashes["result_sha256"]
    assert plan.provenance["case_payload_sha256"] == _file(tmp_path / "case.h5")["sha256"]
    assert "case_payload_sha256" not in hashes
    assert "study_id" not in phase.compact(plan.provenance)
    assert tmp_path.name not in phase.compact(plan.provenance)
    assert plan.preview["warning_sha256"] and plan.preview["export_allowed"]
    dest = tmp_path / "out"
    for wrong in (None, "0" * 64):
        with pytest.raises(phase.BundleError, match="confirmed_warning_sha256"):
            phase.write_phase_bundle(plan, dest, confirmed_warning_sha256=wrong)
        assert not dest.exists()
    receipt = _write(plan, dest)
    files = phase.verify_phase_bundle(dest, plan=plan, expected_files=receipt["files"])
    assert len(files) == 14 and files[-1]["sha256"] == receipt["provenance_sha256"]
    verified = verify_sealed_v2_bundle(dest, expected_provenance_sha256=receipt["provenance_sha256"])
    assert verified["mapping"]["plan_sha256"] == receipt["plan_sha256"]

    spec = dict(config.zones.config)
    row = dict(status="completed", index=0, x_decision=spec.pop("x_decision"))
    report = dict(format="optimization_v1", status="completed", history=[row], pareto_indices=[0],
                  field_spec=spec)
    design = dict(kwargs, source_kind="design", report=report,
                  accepted=dict(archive=archive, index=0, original=dict(kind="continuous", field_spec=spec)),
                  source_hashes=dict(hashes, output_sha256=_digest(report), row_sha256=_digest(row)))
    selected = phase.build_standalone_phase_plan(config, **design)
    assert selected.preview["stamp"]["source_kind"] == "design"
    assert selected.preview["plan_sha256"] != plan.preview["plan_sha256"]
    assert selected.mapping["content_sha256"] == plan.mapping["content_sha256"]
    mismatch = dict(row, x_decision=[7.1, *row["x_decision"][1:]])
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.build_standalone_phase_plan(config, **dict(
            design, report=dict(report, history=[mismatch]),
            source_hashes=dict(design["source_hashes"], row_sha256=_digest(mismatch)),
        ))

    for key in (*hashes, "case_yaml_sha256", "case_payload_sha256"):
        stale = dict(kwargs, source_hashes=dict(hashes, **{key: "0" * 64}))
        with pytest.raises(phase.BundleError, match="evidence_invalid"):
            phase.build_standalone_phase_plan(config, **stale)
    for key in ("case_id", "result_id"):
        stale = dict(kwargs, accepted=dict(archive=dict(archive, **{key: "different"})))
        with pytest.raises(phase.BundleError, match="evidence_invalid"):
            phase.build_standalone_phase_plan(config, **stale)
    changed = config.to_dict()
    changed["zones"]["config"]["x_decision"][1] += 0.1
    plain_run = dict(archive)
    del plain_run["case_dir"]
    stale = dict(kwargs, accepted=dict(archive=plain_run), source_hashes=dict(hashes, config_sha256=_digest(changed)))
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.build_standalone_phase_plan(changed, **stale)


def test_screening_row_binds_design_config_and_archive_digest(tmp_path):
    cfg, task, accepted, *_ = _phase_source(tmp_path)
    g = cfg["geometry"]
    row = dict(feasible=True, topology=g["tpms"], L_cell_mm=g["L_cell_mm"], t_wall_mm=g["t_wall_mm"],
               Lx_m=g["L_dom_m"], s_m=g["H_dom_m"], height_m=g["Lz_m"])
    report = dict(format="quick_design_record_v1", partial=False, termination_reason="completed",
                  screening=True, rows=[row])
    hashes = dict(output_sha256=_digest(report), row_sha256=_digest(report["rows"][0]), config_sha256=_digest(cfg))
    kwargs = dict(sample=task["sample"], source_kind="design", source_hashes=hashes,
                  accepted=dict(accepted, index=0), report=report)
    plan = phase.build_standalone_phase_plan(cfg, **kwargs)
    stamp = plan.preview["stamp"]
    assert stamp["source_kind"] == "design" and stamp["integrity"] == "screening_verified"
    assert stamp["source_sha256"] == hashes["output_sha256"]
    assert stamp["row_sha256"] == hashes["row_sha256"]
    assert "study_id" not in phase.compact(plan.mapping)
    assert len(_write(plan, tmp_path / "out")["files"]) == 14
    row["L_cell_mm"] += 0.1
    with pytest.raises(phase.BundleError, match="stale_source"):
        phase.build_standalone_phase_plan(cfg, **kwargs)
    hashes["row_sha256"] = _digest(row)
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.build_standalone_phase_plan(cfg, **kwargs)


def test_phase_cancel_and_failed_stream_leave_no_bundle(tmp_path, monkeypatch):
    args = _phase_source(tmp_path)
    cfg, task = args[:2]
    stop = cancel_flag()
    stop.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        phase.build_standalone_phase_plan(
            cfg, sample=task["sample"], source_kind="config", source_hashes={}, cancel=stop
        )
    plan = desktop.plan(*args)
    dest = tmp_path / "new"
    _write(plan, tmp_path / "good")
    with pytest.raises(RuntimeError, match="cancelled"):
        phase.verify_phase_bundle(tmp_path / "good", plan=plan, cancel=stop)

    stop = cancel_flag()
    blocks = phase._blocks

    def interrupt(*args):
        for part in blocks(*args):
            yield part
            stop.cancel()

    monkeypatch.setattr(phase, "_blocks", interrupt)
    with pytest.raises(RuntimeError, match="cancelled"):
        _write(plan, dest, cancel=stop)
    assert not dest.exists() and not list(tmp_path.glob(".ntop-*"))


def test_exclusive_publication_and_precommit_conflict(tmp_path, monkeypatch):
    plan = desktop.plan(*_phase_source(tmp_path))
    dest = tmp_path / "new"
    first = _write(plan, dest)
    with pytest.raises(phase.BundleError, match="path_denied"):
        _write(plan, dest)
    assert phase.verify_phase_bundle(dest, plan=plan) == first["files"]

    other = tmp_path / "conflict"
    verify = phase.verify_phase_bundle

    def create_after_verification(*args, **kwargs):
        files = verify(*args, **kwargs)
        other.mkdir()
        (other / "keep").write_bytes(b"untouched")
        return files

    monkeypatch.setattr(phase, "verify_phase_bundle", create_after_verification)
    with pytest.raises(phase.BundleError, match="path_denied"):
        _write(plan, other)
    assert [p.name for p in other.iterdir()] == ["keep"]
    assert (other / "keep").read_bytes() == b"untouched" and not list(tmp_path.glob(".ntop-*"))


def test_symlinks_are_not_bundle_members_or_destinations(tmp_path):
    plan = desktop.plan(*_phase_source(tmp_path))
    target = tmp_path / "target"
    _write(plan, target)
    linked = tmp_path / "link"
    try:
        linked.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("The Windows account cannot create symbolic links.")
        raise
    with pytest.raises(phase.BundleError, match="path_denied"):
        _write(plan, linked)
    with pytest.raises(phase.BundleError, match="path_denied"):
        _write(plan, linked / "bundle")
    with pytest.raises(phase.BundleError, match="evidence_invalid"):
        phase.verify_phase_bundle(linked, plan=plan)
    member = target / "phase_y.csv"
    actual = member.rename(tmp_path / "real.csv")
    member.symlink_to(actual)
    with pytest.raises(phase.BundleError, match="path_denied"):
        phase.verify_phase_bundle(target, plan=plan)


@pytest.mark.parametrize("dimension", [2, 3])
def test_csv_v1_relative_archive_and_content_digest(tmp_path, dimension):
    cfg = _phase_source(tmp_path, dim=dimension)[0]
    spec = dict(spline_order=1, n_ctrl_x=2, n_ctrl_y=2, symmetric_y=False,
                L_bounds=[4.0, 8.0], t_bounds=[0.3, 0.6])
    if dimension == 3:
        spec["n_ctrl_z"] = 2
    count = 2 ** dimension
    row = dict(index=0, x_decision=[7.0] * count + [0.55] * count, status="completed",
               directory=str(tmp_path / "private-host-directory"))
    report = dict(format="optimization_v1", status="completed", history=[row], pareto_indices=[0],
                  field_spec=spec, conditions=[dict(config=cfg)], dimension=dimension)
    counts = [4, 3, 2][:dimension]
    first, second = tmp_path / "first", tmp_path / "second"
    receipt = export_standalone_csv_bundle(report, 0, first, counts)
    assert receipt == export_standalone_csv_bundle(report, 0, second, counts)
    names = ["Lfield.csv", "tfield.csv", "geometry.csv", "controls.csv", "provenance.json"]
    assert set(f.name for f in first.iterdir()) == set(names)
    assert [_file(first / name) for name in names] == receipt["files"]
    assert receipt["content_sha256"] == _digest(receipt["files"])
    assert receipt["provenance_sha256"] == _file(first / "provenance.json")["sha256"]
    raw = (first / "provenance.json").read_bytes()
    assert b"private-host-directory" not in raw and tmp_path.name.encode() not in raw
    doc = json.loads(raw)
    assert doc["format"] == receipt["format"] == "tm1.ntop-csv/1" and doc["sampling"] == "boundaries"
    assert [doc[k] for k in ("csv_L", "csv_t", "csv_geometry", "csv_controls")] == names[:4]
    assert "plan_sha256" not in doc and "plan_sha256" not in receipt
    legacy = export_study_design(report, 0, tmp_path / "legacy", counts)
    assert Path(legacy["csv_L"]).is_absolute() and legacy["source"]["directory"] == row["directory"]
    for name in names[:4]:
        assert (first / name).read_bytes() == (tmp_path / "legacy" / name).read_bytes()
    with pytest.raises(phase.BundleError, match="path_denied"):
        export_standalone_csv_bundle(report, 0, first, counts)
    row["x_decision"][0] += 0.1
    changed = export_standalone_csv_bundle(report, 0, tmp_path / "changed", counts)
    assert changed["content_sha256"] != receipt["content_sha256"]
    with pytest.raises(ValueError, match="symmetric_y"):
        export_standalone_csv_bundle(dict(report, field_spec=dict(spec, symmetric_y=row["directory"])),
                                     0, tmp_path / "bad", counts)
    report["pareto_indices"] = []
    with pytest.raises(ValueError, match="Pareto"):
        export_standalone_csv_bundle(report, 0, tmp_path / "bad", counts)
    assert not (tmp_path / "bad").exists()
