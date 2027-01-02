"""Resolve report sources from pinned Study evidence. Never grant a field handle."""

from hashlib import sha256
import json
import math
import re
import struct

from .study_protocol import ADJOINT_REPORT_FORMAT, reject
from .study_security import digest, pinned_tree, read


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
ADJOINT_UNITS = dict(Q_adv_A="W", Q_adv_B="W", dP_A="Pa", dP_B="Pa", T_out_A="K", T_out_B="K")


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


def adjoint_cost(task):
    """Bound the work for one new attempt. Do not charge a restart."""
    settings = task["adjoint"]
    evaluations = settings["max_evaluations"]
    grid = [task["base"]["config"]["solver"]["N" + a] for a in "xyz"]
    controls = [task["field_spec"]["n_ctrl_" + a] for a in "xyz"]
    return dict(evaluations=evaluations, steps=settings["steps"], grid=grid,
                control_dim=2 * math.prod(controls), solves_bound=4 * evaluations + 2,
                official_recomputes=2, qc=settings["qc"])


def _trace(report):
    rows = report["history"]
    require(rows and all(r["source"] == "geometry_surrogate_v1" for r in rows))
    return dict(source="geometry_surrogate_v1", accepted_steps=len(rows) - 1,
                evaluations=report["budget"]["evaluations"],
                max_replay_defect=max(r["replay_defect"] for r in rows),
                max_linear_residual=max(r["linear_residual"] for r in rows))


def _adjoint_basis(view, original, report):
    """Expose only committed roles. A paused attempt has no result references."""
    refs = []
    for i, role in enumerate(("baseline", "candidate")):
        item = report["official"][role]
        if item is None:
            continue
        pick = view["details"][i]["choices"][0]["pick"]
        require(pick == dict(key=dict(ref=view["ref"], index=i, row_sha256=item["row_sha256"]),
                             condition_id="base", grid="coarse", variant="field"))
        refs.append(dict(kind="study", pick=pick, result_id=item["result_id"],
                         **select(item["source_hashes"], "config_sha256", "result_sha256", "metrics_sha256")))
    require(len(refs) == len(view["details"]) and len(refs) in (0, 2))
    return dict(format=ADJOINT_REPORT_FORMAT, references=refs, trace=_trace(report),
                states=report["certification"]["states"], cost=adjoint_cost(original))


def _adjoint_column(column, original, report):
    # resolve_design has verified both archives and the committed prefix under the same pin.
    pick = column["reference"]["pick"]
    role = ("baseline", "candidate")[pick["key"]["index"]]
    row = report["official"][role]
    require(report["format"] == ADJOINT_REPORT_FORMAT and row["source"] == "official"
            and row["role"] == role and row["row_sha256"] == pick["key"]["row_sha256"]
            and row["units"] == ADJOINT_UNITS and row["result_id"] == column["reference"]["result_id"])
    require(column["metrics"]["Q"] == metric(abs(row["metrics"]["Q_adv_A"]), "W"))
    for key, unit in ADJOINT_UNITS.items():
        value = metric(row["metrics"][key], unit)
        if key in column["metrics"]:
            require(column["metrics"][key] == value)
        column["metrics"][key] = value
    for side in "AB":
        column["metrics"]["mass_flow_" + side] = metric(row["inlet_mass_kg_s"][side], "kg/s")
    spec = original["field_spec"]
    shape = [spec["n_ctrl_" + a] for a in "xyz"]
    n = math.prod(shape)
    controls = row["config"]["zones"]["config"]["x_decision"]
    require(len(controls) == 2 * n)
    cert = report["certification"]
    qc = (report["quality"] or {}).get("qc", {})
    official = {}
    for name, item in report["official"].items():
        q = item["qualification"]
        official[name] = dict(**select(item, "row_sha256", "result_id", "metrics", "inlet_mass_kg_s"),
                              qualification=dict(physical=select(q["physical"], "passed", "status"),
                                                 design=select(q["design"], "status", "eligible", "reasons")),
                              calibration_evidence=dict(overall=select(item["calibration_evidence"]["overall"],
                                                                       "status", "evidence_sha256")))
    column["adjoint"] = dict(
        format=ADJOINT_REPORT_FORMAT, task_sha256=seal(original), role=role, official=official,
        **select(row, "source", "source_step", "control_sha256", "sampled_sha256", "sampled_ranges_mm"),
        control_shape=shape, control_ranges_mm=[[min(c), max(c)] for c in (controls[:n], controls[n:])],
        states=cert["states"], comparison=cert["comparison"], design_reasons=cert["design"]["reasons"],
        calibration_warnings=sorted({r["code"] for r in row["calibration_evidence"]["overall"]["reasons"]}),
        qc_warnings=qc.get("warnings", []), qc_failures=qc.get("failures", []),
        qc_unresolved=qc.get("unresolved", []), trace=_trace(report),
    )


def report_read(store, request):
    from tm1.applications.design.record import FILE_NAME
    from tm1.applications.optimization import ntop_mapping as nt
    from .study_api import resolve_design
    from .study_store import checked_view

    pick = request.get("pick")
    ref = pick["key"]["ref"] if pick else request["ref"]
    sid, aid = ref["study_id"], ref["attempt_id"]
    view, accepted = store.view(sid, aid, ref["revision"], ref["evidence_sha256"])
    original = accepted["original"]
    adjoint = original["kind"] == "adjoint"
    if view["ref"] != ref or view["partial"] and (not adjoint or pick):
        reject("not_ready")
    folder = store.base / sid / "attempts" / aid
    source = folder / "out"
    if not pick:
        basis = dict(ref=ref, original=original, count=len(view["details"]), read_only=view["read_only"],
                     recommendation_revision=view.get("recommendation_revision"))
        if adjoint:
            from tm1.applications.optimization.adjoint_study import checked_report

            commit, a, evidence, _ = checked_view(store.root, store.final, folder, ref["evidence_sha256"])
            require(a == accepted and a["study_id"] == sid and a["attempt_id"] == aid
                    and evidence["format"] == ADJOINT_REPORT_FORMAT)
            with pinned_tree(store.root, source, evidence["files"]):
                report = checked_report(source, original, commit["state"])
                basis["adjoint"] = _adjoint_basis(view, original, report)
            basis["read_only"] |= view["partial"] or view["item"]["head"] != ref
        return basis
    detail = store._detail(view, pick["key"])
    if not any(c["pick"] == pick and c["load"]["enabled"] for c in detail["choices"]):
        reject("stale_source")
    row, = (r for r in detail["metrics"] if all(r[k] == pick[k] for k in ("grid", "variant", "condition_id")))
    commit, a, evidence, _ = checked_view(store.root, store.final, folder, ref["evidence_sha256"])
    require(a == accepted and commit["state"] == "completed" and a["study_id"] == sid and a["attempt_id"] == aid)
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
            if adjoint:
                require(evidence["format"] == ADJOINT_REPORT_FORMAT)
                _adjoint_column(column, original, read(source / record))
        return dict(format="StudyFacts/v1", column=column, quality=quality,
                    verify=detail["verify"]["enabled"], recommendation_revision=view.get("recommendation_revision"))
