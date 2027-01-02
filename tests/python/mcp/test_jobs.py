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


def test_preview_grid_reports_spacing_per_axis(tmp_path):
    from tests.python.worker.test_desktop_hx_matrix import cfg

    raw = cfg(dim=2, layout="").to_dict()
    raw["solver"]["Ny"] = 8
    with Client(tmp_path / "root") as c:
        for height, width, kind, nonuniform in (
            (0.03125, 0.03125, "uniform", False),
            (0.03125, 0.015625, "port-aligned", False),
            (0.046, 0.023, "port-aligned", False),  # Equal spacing with roundoff.
            (0.03125, 0.014, "port-aligned", True),
        ):
            raw["geometry"]["H_dom_m"] = height
            raw["bc_A"].update(in_ctr=height / 2, out_ctr=height / 2, in_w=width, out_w=width)
            grid = c.call("preview_grid", dict(profile="desktop_hx_v1", config=raw))
            assert grid["counts"] == [8, 8]
            assert grid["grid_kind"] == kind
            assert grid["nonuniform"] is nonuniform


def _reject_event_offset(c, page, section, **identity):
    for seq in (0, page["last_seq"]):
        error = c.call("job_status", dict(identity, section=section, after_seq=seq), rejected="invalid")
        assert error["field"] == "after_seq" and "cursor" in error["message_zh"]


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
    _reject_event_offset(c, page, "metrics", request_id=rid)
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
    _reject_event_offset(c, page, "quality", job_id=job["job_id"])
    assert c.call("job_status", dict(job_id=job["job_id"], cursor=page["next"]))["quality"]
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


def _design_calls(design, config):
    args = dict(source=dict(design=design), sample=PHASE)
    return [
        ("study_load_design", dict(design=design, current_config=config)),
        ("lattice_qc", args),
        ("export_ntop_bundle", dict(args, op="preview", route="phase_v2")),
    ]


def _missing_variant(c, design, config):
    for name, args in _design_calls(design, config):
        for dry in (True, False):
            c.call(name, dict(args, dry_run=dry, request_id=uid()), rejected="stale_source")


@pytest.mark.parametrize("layout", ["XY", ""])
def test_phase_counts_on_selected_hx_design(tmp_path, layout):
    from tests.python.worker.test_desktop_hx_matrix import cfg

    params = study("parametric")
    params.update(config=cfg(layout=layout).to_dict(), profile="desktop_hx_v1")
    params["search"]["n_init"] = 1
    params["parametric_space"].update(
        variables=["L_dom_m", "H_dom_m"], bounds=[[0.05, 0.08], [0.025, 0.05]], min_cells_per_axis=2
    )
    params["parametric_requirements"]["conditions"]["current"].update(dP_A_max_Pa=1e5, dP_B_max_Pa=1e5)
    with Client(tmp_path / "root") as c:
        result = c.run("optimize_start", **params)
        row = result["pareto"][0]
        fine = c.run(
            "fine_check", study=result["study"], mode="single", expected_revision=result["revision"],
            design_index=row["index"], row_sha256=row["row_sha256"], fine_grid=[12, 9, 6],
        )
        checked = next(r for r in fine["pareto"] if r["index"] == row["index"])
        design = dict(study=fine["study"], index=row["index"], row_sha256=checked["row_sha256"],
                      condition_id="current", grid="coarse")
        for name, args in _design_calls(design, params["config"])[1:]:
            if layout:
                for counts in ([2, 2, 2], [2, 3, 3], [3, 2, 3], [3, 3, 2]):
                    req = dict(args, sample=dict(PHASE, counts=counts), request_id=uid())
                    for dry in (True, False):
                        c.call(name, dict(req, dry_run=dry), rejected="invalid")
                args["sample"] = dict(PHASE, counts=[4, 4, 4])
            assert c.call(name, dict(args, request_id=uid(), dry_run=True))["admissible"]
            assert c.run(name, **args)["variant"] == "rounded"


def _check_variants(c, design, config, doc):
    index = design["index"]
    hashes = {}
    for selection in ({}, dict(variant="raw"), dict(variant="rounded"), dict(grid="fine")):
        variant = selection.get("variant", "rounded")
        calls = _design_calls(dict(design, **selection), config)
        results = []
        for name, args in calls:
            assert c.call(name, dict(args, dry_run=True, request_id=uid()))["admissible"]
            results.append(c.run(name, **args))
        loaded, qc, preview = results
        assert loaded["source"]["variant"] == variant
        assert {r["variant"] for r in results} == {variant}
        assert {r["config_sha256"] for r in results} == {digest(loaded["config"])}
        assert qc["plan_sha256"] == preview["plan_sha256"]
        assert qc["phase_plan_sha256"] == preview["phase_plan_sha256"]
        geometry = loaded["config"]["geometry"]
        rounded = doc["fine_checks"][str(index)]["rounding"]["rounded_x_decision"]
        expected = rounded if variant == "rounded" else doc["history"][index]["x_decision"]
        assert [geometry["L_cell_mm"], geometry["t_wall_mm"]] == expected
        if not selection.get("grid"):
            hashes[selection.get("variant")] = (qc["config_sha256"], qc["phase_plan_sha256"])
    assert hashes[None] == hashes["rounded"]
    assert all(a != b for a, b in zip(hashes["raw"], hashes["rounded"]))
    _missing_variant(c, dict(design, grid="fine", variant="raw"), config)
    _missing_variant(c, dict(design, condition_id="absent"), config)


@pytest.mark.timeout(360)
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
        _reject_event_offset(c, page, "pareto", job_id=ref["job_id"])
        if "next" in page:
            more = c.call("job_status", dict(job_id=ref["job_id"], cursor=page["next"]))
            assert more["pareto"][0]["row_sha256"] == result["pareto"][1]["row_sha256"]
        design = dict(study=ref, index=row["index"], row_sha256=row["row_sha256"])
        if kind == "parametric":
            design.update(grid="coarse", condition_id="current")
            _missing_variant(c, dict(design, variant="rounded"), params["config"])
            _missing_variant(c, dict(design, grid="fine"), params["config"])
        loaded = c.run("study_load_design", design=design, current_config=params["config"])
        assert loaded["config_sha256"] == digest(loaded["config"])
        assert loaded["variant"] == ("raw" if kind == "parametric" else "field")
        volume = c.run("export_paraview", source=dict(design=design), options=dict(fields=["Ta"]))
        assert volume["role"] == "design" and volume["arrays"][0]["name"] == "Ta"
        saved = c.root / "exports" / volume["artifact_id"] / "result.vtr"
        assert file_info(saved)["sha256"] == volume["sha256"]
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
            checked = next(r for r in fine["pareto"] if r["index"] == row["index"])
            _check_variants(
                c, dict(design, study=fine["study"], row_sha256=checked["row_sha256"]), params["config"], doc
            )
        else:
            assert fine["checks"] == [
                dict(
                    index=row["index"], state="recomputed", feasible=None, reason="no_engineering_constraints"
                )
            ]
            assert fine["verified"] == fine["flipped"] == []
        c.call("fine_check", dict(follow, request_id=uid()), rejected="stale_revision")


@pytest.mark.parametrize("tight,multiple", [(True, False), (False, False), (True, True)])
def test_continuous_fine_constraints(tmp_path, tight, multiple):
    from tm1.applications.optimization.optimization_job import condition_inputs
    from tm1.data_types.compute_config import ComputeConfig

    params = optimization(kind="continuous", mode="min_mass")
    params.update(config=params.pop("base")["config"], profile="legacy")
    limits = params["mass_requirements"]["conditions"]
    if multiple:
        _, cfg, a, b = condition_inputs(ComputeConfig.from_dict(params["config"]), None)[0]
        limits["loose"] = dict(limits["current"])
        params["conditions"] = [
            dict(
                condition_id=cid,
                T_in_A_K=cfg.fluid_A.T_in_K,
                T_in_B_K=cfg.fluid_B.T_in_K,
                P_in_A_Pa=cfg.fluid_A.P_in_Pa,
                P_in_B_Pa=cfg.fluid_B.P_in_Pa,
                mass_flow_A_kg_s=a,
                mass_flow_B_kg_s=b,
            )
            for cid in limits
        ]
    if tight:
        limits["current"]["dP_B_max_Pa"] = 2640.5
    with Client(tmp_path / "root") as c:
        result = c.run("optimize_start", **params)
        row = result["pareto"][0]
        index = row["index"]
        fine = c.run(
            "fine_check",
            study=result["study"],
            mode="single",
            expected_revision=result["revision"],
            design_index=index,
            row_sha256=row["row_sha256"],
            fine_grid=[16, 12, 8],
        )
        doc = json.loads((c.root / "studies" / fine["study"]["job_id"] / "optimization.json").read_bytes())
        actual = doc["continuous_checks"][str(index)]["fine_constraint_checks"]
        page = c.call("job_status", dict(job_id=fine["study"]["job_id"], section="pareto", limit=1))
        coarse = page["pareto"][0]["constraint_checks"]
        assert coarse == doc["history"][index]["constraint_checks"]
        assert coarse["current"]["feasible"] is True
        assert (actual["current"]["dP_B_Pa"] > limits["current"]["dP_B_max_Pa"]) is tight
        assert fine["verified"] == ([] if tight else [index])
        assert fine["flipped"] == ([index] if tight else [])
        assert fine["checks"] == [
            dict(
                index=index,
                state="flipped" if tight else "passed",
                feasible=not tight,
                reason="fine_constraints_exceeded" if tight else None,
                fine_constraint_checks={
                    cid: dict(
                        feasible=cid != "current" or not tight,
                        exceeded=["pressure_excess_B"] if cid == "current" and tight else [],
                    )
                    for cid in limits
                },
            )
        ]
