"""Resolve report sources from pinned Study evidence. Never grant a field handle."""

from hashlib import sha256
import json
import math
import re
import struct

from .study_protocol import reject
from .study_security import digest, pinned_tree


def canonical(value):
    """Encode typed report numbers without rounding or changing signed zero."""
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError
        return '"' + struct.pack(">d", value).hex() + '"'
    if type(value) is int and abs(value) >= 2**53:
        raise ValueError
    if isinstance(value, dict):
        return "{" + ",".join(canonical(k) + ":" + canonical(value[k]) for k in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(canonical, value)) + "]"
    if isinstance(value, str):
        return '"' + re.sub(r'["\\\x00-\x1f]', lambda m: (
            "\\" + m[0] if m[0] in '"\\' else f"\\u{ord(m[0]):04x}"), value) + '"'
    return json.dumps(value, allow_nan=False)


def seal(value):
    return sha256(canonical(value).encode("utf-8")).hexdigest()


def require(ok):
    if not ok:
        reject("evidence_invalid")


def units(dim):
    return dict(Q="W" if dim == 3 else "W/m", dP_A="Pa", dP_B="Pa", T_out_A="K", T_out_B="K",
                energy_imbalance_rel="1", LMTD="K", UA="W/K" if dim == 3 else "W/(m K)", U="W/(m2 K)",
                effectiveness="1", NTU="1", **{key + "_" + side: unit for side in "AB" for key, unit in
                (("h_v", "W/(m3 K)"), ("h_A", "W/(m2 K)"), ("Nu", "1"), ("Re", "1"), ("f_D", "1"), ("f_F", "1"))})


SCREEN = dict(Q_W="W", Q_cold_W="W", dP_hot_frac="1", dP_cold_frac="1",
              T_out_hot_K="K", T_out_cold_K="K", dP_A_Pa="Pa", dP_B_Pa="Pa")
WALL = ("min_normal_mm", "min_clearance_mm", "clearance_lower_mm", "min_required_mm")


def metric(value, unit, status=None):
    status = status or ("available" if value is not None else "insufficient_data")
    require((status == "available" and type(value) in (int, float) and math.isfinite(value))
            or (status in ("unsupported", "insufficient_data", "invalid") and value is None))
    return dict(value=value, unit=unit, status=status)


def select(source, *keys):
    return {k: source.get(k) for k in keys}


def qc_summary(item, ref):
    if not item:
        return None
    qc = item["qc"]
    wall, topo = qc.get("wall") or {}, qc.get("continuous_topology") or {}
    metrics = {k: metric(wall.get(k), "mm") for k in WALL}
    metrics["unresolved_boxes"] = metric(topo.get("unresolved_boxes"), "1")
    return dict(reference=ref, **select(item, "source_sha256", "phase_plan_sha256", "plan_sha256",
                "qc_sha256", "sample", "domain_mm"), **select(qc, "coverage", "state", "failures",
                "unresolved", "export_allowed"), policy_sha256=digest([qc["version"], item["sample"], qc["scope"]]),
                wall=select(wall, *WALL, "state", "certified", "coverage", "code", "worst_xyz_mm",
                            "min_normal_xyz_mm", "clearance_pair_mm"),
                continuous_topology=select(topo, "certified", "scope", "code", "unresolved_boxes", "boxes_evaluated"),
                openings=[select(p, "side", "face", "role", "connected_mm2", "own_mm2", "opposite_mm2")
                          for p in qc.get("ports", [])],
                distortion=select(qc.get("distortion") or {}, "unresolved_count", "normalized_frobenius_max"),
                metrics=metrics)


def _solved(column, run, cfg, row, stamp, evidence):
    from tm1.file_io.metrics_io import load_metrics
    from tm1.file_io.result_io import load_result_header
    from .history_store import solved_evidence

    header = load_result_header(run / "results.h5", include_model_parameters=False)
    perf = load_metrics(run / "metrics.json")
    axes = [list(map(float, header.grid["d" + a])) for a in header.grid["axis_order"]]
    shape = list(map(len, axes))
    require(header.result_id == row["result_id"] == perf.source_result_id == stamp["result_id"]
            and header.case_id == row["case_id"] and (not row["shape"] or row["shape"] == shape)
            and any(all(a.get(k) == row[k] for k in ("result_id", "case_id", "condition_id", "grid", "variant"))
                    for a in evidence["artifacts"]))
    metrics = {}
    for key, unit in units(len(shape)).items():
        if key in perf.metrics:
            item = perf.metrics[key]
            require(item.spec.unit == unit)
            metrics[key] = metric(item.value, unit, item.status)
    require({"Q", "dP_A", "dP_B", "T_out_A", "T_out_B", "energy_imbalance_rel"} <= metrics.keys())
    design = perf.qualification["design"]
    gates = design["requirements"]
    require(gates["convergence"] is header.run_status["converged"])
    column.update(metrics=metrics, actual_shape=shape, axes_sha256=digest(axes),
                  converged=gates["convergence"], physics_ok=gates["physical"],
                  applicability_ok=gates["applicability"], eligibility=design["status"],
                  reasons=list(design["reasons"]))
    if column["policy"] == "desktop_hx_v1":
        full = row["calibration_evidence"]
        prepared = header.metadata["parameters"]["calibration_evidence"]
        record = solved_evidence(header, cfg, dict(resources_sha256=full["resources_sha256"],
                                 evidence_sha256=prepared["overall"]["evidence_sha256"]), stamp["result_id"])
        require(full == record and record["dimension"] == len(shape))
        summary = select(record, "policy_id", "stage", "resources_sha256", "formula_version", "config_sha256")
        summary.update(select(record["overall"], "status", "evidence_sha256"))
        for side in "AB":
            s = record["sides"][side]
            f = cfg["fluid_" + side]
            require(s["fluid"] == f["type"] and s["resolved_u_mps"] == f["u_mps"]
                    and s["topology"] == column["topology"] and s["drag_basis"]["side"] == side)
            inlet = column["inlets"][side]
            if s["prescribed_mass_kg_s"] is not None:
                inlet.update(control="mass", mass_flow_kg_s=s["prescribed_mass_kg_s"])
            summary[side] = dict(**select(s, "fluid", "source_fluid", "resolved_u_mps", "measured_match",
                                        "campaign_record_id"), **select(s["drag"], "sK", "sF_mode"),
                                 thermal=s["thermal"]["mode"], reason_count=len(s["reasons"]))
        column.update(calibration_evidence=summary, resources_sha256=record["resources_sha256"],
                      formula_version=record["formula_version"])
    else:
        require("calibration_evidence" not in header.metadata and "calibration_evidence" not in row)


def report_read(store, request):
    from tm1.applications.design.record import FILE_NAME
    from tm1.applications.optimization import ntop_mapping as nt
    from .study_api import resolve_design
    from .study_store import checked_view

    pick = request.get("pick")
    ref = pick["key"]["ref"] if pick else request["ref"]
    sid, aid = ref["study_id"], ref["attempt_id"]
    view, accepted = store.view(sid, aid, ref["revision"], ref["evidence_sha256"])
    if view["partial"] or view["ref"] != ref:
        reject("not_ready")
    original = accepted["original"]
    if not pick:
        return dict(ref=ref, original=original, count=len(view["details"]), read_only=view["read_only"],
                    recommendation_revision=view.get("recommendation_revision"))
    detail = store._detail(view, pick["key"])
    if not any(c["pick"] == pick and c["load"]["enabled"] for c in detail["choices"]):
        reject("stale_source")
    row, = (r for r in detail["metrics"] if all(r[k] == pick[k] for k in ("grid", "variant", "condition_id")))
    folder = store.base / sid / "attempts" / aid
    commit, a, evidence, _ = checked_view(store.root, store.final, folder, ref["evidence_sha256"])
    require(a == accepted and commit["state"] == "completed" and a["study_id"] == sid and a["attempt_id"] == aid)
    source = folder / "out"
    with pinned_tree(store.root, source, evidence["files"]):
        cfg, artifact, _ = resolve_design(source, original, pick)
        screening = pick["grid"] == "screening"
        require(screening == (artifact is None) == (pick["variant"] == "screening"))
        stamp = nt.verify_result(cfg, nt.field(cfg), artifact) if artifact else {}
        reference = dict(kind="study", pick=pick, config_sha256=digest(cfg),
                         **select(stamp, "result_id", "result_sha256", "metrics_sha256"))
        if request.get("expected", reference) != reference:
            reject("stale_source")
        record = FILE_NAME if original["kind"] == "quick" else "optimization.json"
        files = {f["name"]: f["sha256"] for f in evidence["files"]}
        design = dict(config=cfg, pick=pick, config_sha256=digest(cfg), source_sha256=files[record], verified=stamp)
        quality = qc_summary(store.quality_for(design), reference)
        inlets = {}
        for side in "AB":
            fluid = cfg["fluid_" + side]
            inlets[side] = dict(**select(fluid, "type", "T_in_K", "P_in_Pa", "u_mps", "mass_flow_kg_s"),
                                control="mass" if fluid.get("mass_flow_kg_s") is not None else "velocity")
        smooth = detail.get("smoothness_checks")
        if original.get("smoothness"):
            require(smooth and all(v["limit"] == original["smoothness"]["max_grad_" + k]
                                   for k, v in smooth.items()))
        else:
            require(not smooth)
        column = dict(reference=reference, integrity="screening_verified" if screening else "result_verified",
                      kind=original["kind"], condition=pick["condition_id"], grid=pick["grid"], variant=pick["variant"],
                      dimension=3 if cfg["solver"]["Nz"] > 1 else 2, actual_shape=None, axes_sha256=None,
                      topology=cfg["geometry"]["tpms"], geometry=select(cfg["geometry"], "L_dom_m", "H_dom_m",
                      "Lz_m", "L_cell_mm", "t_wall_mm", "delta_levelset"),
                      ports={s: digest(cfg["bc_" + s]) for s in "AB"}, inlets=inlets,
                      policy="desktop_hx_v1" if store._desktop_task(original) else "cfd_smooth",
                      resources_sha256=None, formula_version=None, settings_sha256=digest({
                          k: v for k, v in cfg.items() if k not in ("fluid_A", "fluid_B", "geometry", "bc_A", "bc_B", "zones")}),
                      build_sha256=a["software"]["build_sha256"], converged=None, physics_ok=None, applicability_ok=None,
                      eligibility="unverified", calibration_evidence=None, smoothness_checks=smooth,
                      metrics={}, reasons=[])
        if screening:
            column["metrics"] = {"screening_" + m["key"]: metric(m["value"], m["unit"])
                                 for m in row["metrics"] if SCREEN.get(m["key"]) == m["unit"]}
        else:
            run = artifact[1]
            for name, key in (("results.h5", "result_sha256"), ("metrics.json", "metrics_sha256")):
                require(files[(run / name).relative_to(source).as_posix()] == stamp[key])
            _solved(column, run, cfg, row, stamp, evidence)
        return dict(format="StudyFacts/v1", column=column, quality=quality,
                    verify=detail["verify"]["enabled"], recommendation_revision=view.get("recommendation_revision"))
