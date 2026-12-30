import json

import pytest

from tests.python.worker.test_study import base, optimization
from tm1.applications.ntop.bridge import verify_sealed_v2_bundle
from tm1.applications.worker.study_security import digest, file_info
from .client import Client, uid

PHASE = dict(route="phase_v2", counts=[2] * 3, sampling="boundaries")


def cube():
    cfg = base()["config"]
    cfg["geometry"].update(L_dom_m=0.007, H_dom_m=0.007, Lz_m=0.007)
    for side in "AB":
        for k in ("in", "out"):
            for suffix in ("", "_z"):
                cfg["bc_" + side][k + suffix + "_ctr"] = 0.0035
                cfg["bc_" + side][k + suffix + "_w"] = 0.007
    cfg["solver"].update(Nx=5, Ny=4, Nz=3)
    return cfg


def archive(c):
    config = cube()
    args = dict(config=config, profile="legacy")
    assert c.call("validate_config", args)["valid"]
    result = c.call(
        "tpms_point",
        dict(topology="Gyroid", L_cell_mm=7.0, t_wall_mm=0.5, k_s_W_mK=16.0, geometry_model="tpms"),
    )
    assert result["porosity_frac"] == pytest.approx(0.780059814453125)
    assert c.call("preview_grid", args)["counts"] == [5, 4, 3]
    rid = uid()
    request = dict(request_id=rid, **args)
    dry = c.call("simulate", dict(request, dry_run=True))
    assert dry["admissible"] and dry["cells"] == 60 and not list((c.root / "jobs").glob("*.json"))
    job = c.call("simulate", request)
    assert c.call("simulate", request)["job_id"] == job["job_id"]
    c.call("simulate", dict(request, timeout_s=42), rejected="conflict")
    status = c.wait(job)
    assert status["summary"]["config_sha256"] == digest(config)
    page = c.call("job_status", dict(request_id=rid, section="metrics", limit=2))
    assert len(page["metrics"]) == 2
    more = c.call("job_status", dict(request_id=rid, cursor=page["next"]))
    assert len(more["metrics"]) == 4
    uri = status["artifacts"][0]["uri"]
    assert c.request("resources/read", dict(uri=uri))["contents"][0]["uri"] == uri
    return status["summary"]["run"]


def bundle(c, ref):
    args = dict(source=dict(run=ref), sample=PHASE)
    job = c.call("lattice_qc", dict(request_id=uid(), **args))
    qc = c.wait(job)["summary"]
    page = c.call("job_status", dict(job_id=job["job_id"], section="quality", limit=1))
    assert len(page["quality"]) == 1 and page["next"]
    c.call(
        "job_status",
        dict(job_id=job["job_id"], cursor=page["next"], section="events"),
        rejected="stale_cursor",
    )
    assert qc["coverage"] == "full_voxel" and qc["export_allowed"]
    pre = c.run("export_ntop_bundle", **args, op="preview", route="phase_v2")
    assert pre["plan_sha256"] == qc["plan_sha256"]
    if pre["warning_sha256"]:
        args["confirmed_warning_sha256"] = pre["warning_sha256"]
    result = c.run("export_ntop_bundle", **args, op="write", route="phase_v2", plan_sha256=pre["plan_sha256"])
    folder = c.root / "bundles" / result["bundle"]["job_id"]
    assert len(list(folder.iterdir())) == len(result["files"]) == 14
    verify_sealed_v2_bundle(folder, expected_provenance_sha256=result["provenance_sha256"])
    return result


def test_real_simulation_qc_and_bundle(tmp_path):
    with Client(tmp_path / "root") as c:
        assert len(c.call("capabilities")["native"]) == 4
        ref = archive(c)
        result = bundle(c, ref)
        assert result["plan_K"] in (4, 8, 12)
        (c.root / "runs" / ref["job_id"] / "metrics.json").write_bytes(b"{}")
        c.call(
            "lattice_qc", dict(request_id=uid(), source=dict(run=ref), sample=PHASE), rejected="stale_source"
        )


def test_design(tmp_path):
    with Client(tmp_path / "root") as c:
        row = dict(
            case=1,
            hot_fluid="air",
            cold_fluid="water",
            mdot_hot_kg_s=0.015,
            mdot_cold_kg_s=0.15,
            T_in_hot_K=380.0,
            T_in_cold_K=300.0,
            P_in_hot_Pa=101325.0,
            P_in_cold_Pa=200000.0,
            Q_W=450.0,
            dT_hot_K=None,
            dP_hot_limit_frac=0.08,
            dP_cold_limit_frac=0.05,
        )
        design = c.run(
            "design_multi_fidelity",
            cases=[row],
            mode="fixed",
            arrangement="cross",
            cell=dict(topology="Gyroid", L_cell_mm=7.0, t_wall_mm=0.6),
            top_k=1,
            port_template=dict(kind="full_open"),
            coarse_grid=[12, 12, 8],
            resize_iterations=0,
            fine_check=False,
            df_mode="cfd_smooth",
        )
        assert len(design["ranked"]) == 1 and not design["desktop_hx_v1"]


def test_hx_policy(tmp_path):
    from tests.python.worker.test_desktop_hx_matrix import cfg

    with Client(tmp_path / "root") as c:
        raw = cfg(layout="").to_dict()
        args = dict(config=raw, profile="desktop_hx_v1")
        c.call("validate_config", dict(args, profile="legacy"), rejected="invalid_profile")
        validated = c.call("validate_config", args)
        assert validated["valid"] and validated["evidence"]
        assert c.call("preview_grid", args)["counts"] == validated["grid"]
        inlet = raw["fluid_A"]
        point = dict(
            topology="Gyroid",
            L_cell_mm=7.0,
            t_wall_mm=0.6,
            k_s_W_mK=16.0,
            fluid=inlet["type"],
            T_in_K=inlet["T_in_K"],
            P_in_Pa=inlet["P_in_Pa"],
            u_mps=inlet["u_mps"],
            co2_geometry=False,
            sco2_nu=raw["sco2_nu"],
            df_mode="experimental",
            profile="desktop_hx_v1",
        )
        assert c.call("tpms_point", point)["calibration_evidence"]["version"] == "PointCalibration/v1"
        c.call("tpms_point", dict(point, df_mode="cfd_smooth"), rejected="invalid")
        result = c.run("simulate", **args)
        proof = result["calibration_evidence"]
        assert validated["evidence"]["stage"] == "prepared" and proof["stage"] == "solved"
        assert proof["config_sha256"] == result["config_sha256"]
        assert proof["resources_sha256"] == validated["evidence"]["resources_sha256"]


def study(kind):
    params = optimization(kind)
    return dict(params, config=params.pop("base")["config"], profile="legacy")


@pytest.mark.parametrize("kind", ["continuous", "parametric"])
def test_sobol_load_fine_and_csv(tmp_path, kind):
    with Client(tmp_path / "root") as c:
        params = study(kind)
        if not c.call("capabilities")["bo"]:
            c.call(
                "optimize_start",
                dict(params, request_id=uid(), search=dict(params["search"], method="qlognehvi")),
                rejected="missing_dependency",
            )
        result = c.run("optimize_start", **params)
        ref = result["study"]
        row = result["pareto"][0]
        page = c.call("job_status", dict(job_id=ref["job_id"], section="pareto", limit=1))
        assert page["pareto"][0]["row_sha256"] == row["row_sha256"]
        design = dict(study=ref, index=row["index"], row_sha256=row["row_sha256"])
        if kind == "parametric":
            design.update(grid="coarse", condition_id="current")
        loaded = c.run("study_load_design", design=design, current_config=params["config"])
        assert loaded["config_sha256"] == digest(loaded["config"])
        if kind == "continuous":
            args = dict(route="csv_v1", source=dict(design=design), sample=dict(counts=[5, 5, 5]))
            pre = c.run("export_ntop_bundle", **args, op="preview")
            written = c.run("export_ntop_bundle", **args, op="write", plan_sha256=pre["plan_sha256"])
            assert len(written["files"]) == 5 and not written["phase_sealed"]
            assert digest(written["files"]) == written["content_sha256"]
            for f in written["files"]:
                assert file_info(c.root / "bundles" / written["bundle"]["job_id"] / f["name"]) == f
        follow = dict(
            study=ref,
            mode="single",
            expected_revision=result["revision"],
            design_index=design["index"],
            row_sha256=design["row_sha256"],
            fine_grid=[16, 12, 8],
        )
        fine = c.run("fine_check", **follow)
        assert fine["parent"] == ref
        if kind == "parametric":
            doc = json.loads(
                (c.root / "studies" / fine["study"]["job_id"] / "optimization.json").read_bytes()
            )
            verdict = doc["fine_checks"][str(row["index"])]["point_verification_status"]
            assert fine["checks"] == [dict(index=row["index"], state=verdict)]
            assert (row["index"] in fine["verified"]) == (verdict in ("passed_formal", "passed_exploration"))
            assert (row["index"] in fine["flipped"]) == (verdict == "flipped")
        else:
            assert fine["checks"] == [dict(index=row["index"], state="recomputed")]
        c.call("fine_check", dict(follow, request_id=uid()), rejected="stale_revision")
