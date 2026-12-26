"""Resolve desktop screening cases and preserve the selected source row."""

import math

from tm1.applications.worker.case_config import decode_desktop_config
from tm1.applications.worker.query import resolve_inlet_flow
from tm1.applications.worker.study_protocol import reject
from tm1.applications.worker.study_security import digest
from tm1.preprocess.api import resolve_fixed_mass_flow_config
from . import record, verify_3d, workflow
from .sizing import _QUICK_FLUIDS


def seed(base):
    cfg, dim, _ = decode_desktop_config(base["config"])
    data = cfg.to_dict()
    warnings = []
    if dim == 2 and not cfg.geometry.Lz_m:
        flows = {s: getattr(cfg, "fluid_" + s).mass_flow_kg_s for s in "AB"}
        warnings.append("请补充物理深度或手填总质量流量，单位深度换热量不能直接换算。")
    else:
        resolved = resolve_inlet_flow(data, True)
        flows = {s: resolved["mass_flow_" + s + "_kg_s"] for s in "AB"}
    a, b = cfg.fluid_A, cfg.fluid_B
    if a.T_in_K <= b.T_in_K:
        warnings.append("请确认 A 为热侧，B 为冷侧。")
    if {a.type, b.type} - set(_QUICK_FLUIDS):
        warnings.append("当前流体不支持快速选型。")
    directions = (cfg.bc_A.dir, cfg.bc_B.dir)
    arrangement = {(0, 3): "cross", (0, 1): "counter"}.get(directions)
    template = None
    if arrangement:
        from tm1.preprocess.grid_preview import preview_grid_config

        preview = preview_grid_config(data)
        if len(preview["ports"]) == 4 and all(p["full_face"] for p in preview["ports"]):
            template = dict(kind="full_open")
        elif dim == 3:
            template = dict(kind="partial_template")
            lengths = (cfg.geometry.L_dom_m, cfg.geometry.H_dom_m, cfg.geometry.Lz_m)
            for side in "AB":
                bc = getattr(cfg, "bc_" + side)
                spans = verify_3d._cross_spans(bc.dir, *lengths)
                spec = dict(dir=bc.dir)
                for end in ("in", "out"):
                    for suffix, span in zip(("", "_z"), spans):
                        for key in ("ctr", "w"):
                            name = end + suffix + "_" + key
                            val = getattr(bc, name)
                            if val is not None:
                                spec[name + "_frac"] = val / span
                template["side_" + side] = spec
            if verify_3d._build_port_bcs(arrangement, *lengths, template) != (
                cfg.bc_A,
                cfg.bc_B,
            ):
                template = None
    return dict(
        base_revision=base["revision"],
        base_sha256=digest(base),
        topology=cfg.geometry.tpms,
        hot_fluid=a.type,
        cold_fluid=b.type,
        T_in_hot_K=a.T_in_K,
        P_in_hot_Pa=a.P_in_Pa,
        mdot_hot_kg_s=flows["A"],
        T_in_cold_K=b.T_in_K,
        P_in_cold_Pa=b.P_in_Pa,
        mdot_cold_kg_s=flows["B"],
        k_s_W_mK=cfg.geometry.k_s_W_mK,
        arrangement=arrangement,
        port_template=template,
        warnings_zh=warnings,
    )


def run(task, original, source, out, context):
    if task["kind"] == "quick":
        for r in task["cases"]:
            fluids = {r["hot_fluid"], r["cold_fluid"]}
            if fluids - set(_QUICK_FLUIDS) or (
                "sco2" in fluids and task["prop_model"] == "mean"
            ):
                reject("unsupported", "task.cases")
        args = {
            k: v
            for k, v in task.items()
            if v is not None
            and k not in ("kind", "cases", "port_template", "based_on_sha256")
        }
        args.update(
            jobs=1,
            df_mode="cfd_smooth",
            inline_cases=task["cases"],
            cases_file="desktop-inline",
        )
    else:
        args = dict(
            screening_record=str(source / record.FILE_NAME),
            verify_3d=dict(
                top_k=1,
                selected_index=task["key"]["index"],
                coarse_grid=task["coarse_grid"],
                fine_grid=task["fine_grid"],
                port_template=original["port_template"],
                df_mode="cfd_smooth",
            ),
        )
    return workflow.search(dict(args, output_dir=str(out)), context)


def resolve(folder, original, pick):
    data = record.read(folder / record.FILE_NAME)
    index = pick["key"]["index"]
    d = record.design(data["rows"][index])
    case = next(
        record.design_case(r)
        for r in original["cases"]
        if str(r["case"]) == pick["condition_id"]
    )
    if not d.feasible or data["partial"] or data["termination_reason"] != "completed":
        reject("not_ready")
    template = original["port_template"]
    k = original["k_s_W_mK"]
    artifact = None
    grid = pick["grid"]
    if grid == "screening":
        dh = verify_3d.tpms_geometry(d.topo, d.l, d.t, k)["D_h"]
        shape = verify_3d.select_verification_grids(
            *verify_3d._design_lengths(d),
            dh,
            port_template_kind=template["kind"],
            require_fine=False,
        )["coarse_grid"]
    else:
        (candidate,) = data["verification_3d"]["candidates"]
        if data["inputs"]["options"]["verify_3d"]["selected_index"] != index:
            reject("stale_source")
        row = next(
            r
            for r in candidate[grid + "_conditions"]
            if r["case"] == case.case and r["status"] == "completed"
        )
        shape = tuple(row["grid"]["N" + a] for a in "xyz")
        directory = (
            folder
            / "fields"
            / ("cand_00_" + verify_3d.cid(d))
            / grid
            / f"case_{case.case}"
        )
        artifact = (directory, directory, row["case_id"], row["result_id"])
    cfg = verify_3d.build_3d_config(d, case, grid=shape, port_template=template, k_s=k)
    resolved = resolve_fixed_mass_flow_config(
        cfg, mass_flow_A_kg_s=case.mdot_h, mass_flow_B_kg_s=case.mdot_c
    )
    flow = resolve_inlet_flow(resolved.to_dict(), True)
    for s, expected in zip("AB", (case.mdot_h, case.mdot_c)):
        if not math.isclose(flow["mass_flow_" + s + "_kg_s"], expected, rel_tol=1e-11):
            reject("evidence_invalid")
    return resolved.to_dict(), artifact
