"""Resolve desktop screening cases and preserve the selected source row."""

import math

from tm1.applications.worker.case_config import decode_desktop_config
from tm1.applications.worker.query import resolve_inlet_flow
from tm1.applications.worker.study_protocol import reject
from tm1.applications.worker.study_security import digest
from tm1.preprocess.api import resolve_fixed_mass_flow_config
from . import record, verify_3d, workflow
from .defaults import _DESKTOP_QUICK_FLUIDS, _QUICK_FLUIDS


def _conditions(task):
    from tm1.preprocess.desktop_hx import accepted_resources_sha256, resources_sha256
    desktop = task.get('desktop_hx_v1', False)
    if type(desktop) is not bool:
        reject("invalid", "task.desktop_hx_v1")
    if desktop:
        from tm1.physical_models.nu_correlations import sco2_effective_nu_config
        if (task.get("parameter_version") != sco2_effective_nu_config().parameter_version
                or task.get("resources_sha256") not in accepted_resources_sha256()):
            reject("evidence_invalid")
        return [dict(r, desktop_hx_v1=True, resources_sha256=resources_sha256()) for r in task["cases"]]
    return task["cases"]


def _saved_cases(data):
    from tm1.preprocess.desktop_hx import resources_sha256
    # record.read verified each original digest. Compare every other field as saved.
    return [dict(row, resources_sha256=resources_sha256()) for row in data["inputs"]["cases"]]


def seed(base):
    from tm1.preprocess.desktop_hx import resources_sha256
    raw = base["config"]
    if (isinstance(raw, dict) and isinstance(raw.get("flags"), dict)
            and raw["flags"].get("desktop_hx_v1") is True):
        from tm1.data_types.compute_config import ComputeConfig
        cfg = ComputeConfig.from_dict(raw)
        if cfg.to_dict() != raw:
            reject("evidence_invalid")
        dim = 3 if cfg.is_3d else 2
    else:
        cfg, dim, _ = decode_desktop_config(raw)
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
    if cfg.flags.desktop_hx_v1 and (cfg.geometry.delta_levelset or cfg.zones.enabled):
        warnings.append("快速选型仅继承工况，搜索均匀对称候选。保留原场或偏置须用完整三维评估。")
    if {a.type, b.type} - set(_DESKTOP_QUICK_FLUIDS if cfg.flags.desktop_hx_v1 else _QUICK_FLUIDS):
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
        **({"desktop_hx_v1": True, "parameter_version": cfg.sco2_nu.parameter_version,
            "resources_sha256": resources_sha256()}
           if cfg.flags.desktop_hx_v1 else {}),
    )


def run(task, original, source, out, context):
    desktop = (task if task["kind"] == "quick" else original).get("desktop_hx_v1", False)
    mode = "experimental" if desktop else "cfd_smooth"
    if desktop and task["kind"] != "quick":
        if _conditions(original) != _saved_cases(record.read(source / record.FILE_NAME)):
            reject("evidence_invalid")
    if task["kind"] == "quick":
        for r in task["cases"]:
            fluids = {r["hot_fluid"], r["cold_fluid"]}
            if fluids - set(_DESKTOP_QUICK_FLUIDS if desktop else _QUICK_FLUIDS) or (not desktop and
                "sco2" in fluids and task["prop_model"] == "mean"
            ):
                reject("unsupported", "task.cases")
        excluded = {"kind", "cases", "based_on_sha256"}
        if task.get("evaluation") != "full_3d":
            excluded.add("port_template")
        args = {
            k: v
            for k, v in task.items()
            if v is not None and k not in excluded
        }
        args.update(
            jobs=1,
            df_mode=mode,
            inline_cases=_conditions(task),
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
                df_mode=mode,
            ),
        )
    return workflow.search(dict(args, output_dir=str(out)), context)


def resolve(folder, original, pick):
    data = record.read(folder / record.FILE_NAME)
    index = pick["key"]["index"]
    d = record.design(data["rows"][index])
    case = next(
        record.design_case(r)
        for r in _conditions(original)
        if str(r["case"]) == pick["condition_id"]
    )
    if not d.feasible or data["partial"] or data["termination_reason"] != "completed":
        reject("not_ready")
    if case.desktop_hx_v1:
        if record.case_row(case) not in _saved_cases(data):
            reject("evidence_invalid")
        verify_3d.check_screening_basis(d, [case])
    template = original["port_template"]
    k = original["k_s_W_mK"]
    artifact = None
    grid = pick["grid"]
    if grid == "screening":
        from .sizing import design_geometry
        dh = design_geometry([case], d.topo, d.l, d.t, k)["D_h"]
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
    cfg = verify_3d.build_3d_config(d, case, grid=shape, port_template=template, k_s=k,
                                   df_mode="experimental" if case.desktop_hx_v1 else "cfd_smooth")
    resolved = resolve_fixed_mass_flow_config(
        cfg, mass_flow_A_kg_s=case.mdot_h, mass_flow_B_kg_s=case.mdot_c
    )
    flow = resolve_inlet_flow(resolved.to_dict(), True)
    for s, expected in zip("AB", (case.mdot_h, case.mdot_c)):
        if not math.isclose(flow["mass_flow_" + s + "_kg_s"], expected, rel_tol=1e-11):
            reject("evidence_invalid")
    return resolved.to_dict(), artifact
