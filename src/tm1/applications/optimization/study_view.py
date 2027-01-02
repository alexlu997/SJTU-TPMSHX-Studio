"""Project immutable native reports into bounded desktop study views."""

import math
import re
from pathlib import Path

from tm1.applications.worker.study_protocol import reject
from tm1.applications.worker.study_security import digest, read, relative
from tm1.file_io.text_file import read_json
from .selection_evidence import audited_continuous_data


def available(ok=True, reason="当前证据不支持此操作。"):
    return dict(enabled=bool(ok), reason_zh=None if ok else reason)


def number(v, positive=False):
    return (
        v
        if type(v) in (float, int) and math.isfinite(v) and (not positive or v > 0)
        else None
    )


def metric(k, v, unit="", limit=None, residual=None):
    labels = {
        "Q_W": "换热量",
        "Q_cold_W": "冷侧换热量",
        "dP_A_Pa": "热侧压降",
        "dP_B_Pa": "冷侧压降",
        "dP_hot_frac": "热侧相对压降",
        "dP_cold_frac": "冷侧相对压降",
        "T_out_hot_K": "热侧出口温度",
        "Q": "热侧放热量",
        "dP_A": "热侧压降",
        "dP_B": "冷侧压降",
        "T_out_A": "热侧出口温度",
        "T_out_B": "冷侧出口温度",
        "mass_flow_A": "热侧质量流量",
        "mass_flow_B": "冷侧质量流量",
        "max_residual": "最大残差",
        "energy_imbalance_rel": "能量不平衡率",
        "T_out_cold_K": "冷侧出口温度",
        "L_cell_mm": "胞元长度",
        "t_wall_mm": "壁厚",
        "L_dom_m": "长度",
        "H_dom_m": "宽度",
        "Lz_m": "高度",
    }
    return dict(
        key=k,
        label_zh=labels.get(k, k),
        value=number(v),
        unit=unit,
        limit=number(limit),
        residual=number(residual),
        reason_zh=None if number(v) is not None else "无有效值",
    )


def metrics(values, limits=None):
    keys = {
        "Q_W": "Q_min_W",
        "dP_A_Pa": "dP_A_max_Pa",
        "dP_B_Pa": "dP_B_max_Pa",
        "dP_hot_frac": "dP_hot_limit_frac",
        "dP_cold_frac": "dP_cold_limit_frac",
        "Q_cold_W": "Q_W",
        "dP_A": "dP_A_max_Pa",
        "dP_B": "dP_B_max_Pa",
    }
    native = (values or {}).get("residuals")
    if isinstance(native, list):
        from .mass_design import CONSTRAINT_KEYS

        native = dict(
            zip(values.get("constraint_keys", CONSTRAINT_KEYS), native, strict=True)
        )
    residual_keys = {
        "Q_W": "heat_shortfall",
        "dP_A_Pa": "pressure_excess_A",
        "dP_B_Pa": "pressure_excess_B",
    }
    result = []
    for k, v in (values or {}).items():
        if isinstance(v, dict) and "spec" in v and "value" in v:
            unit = v["spec"]["unit"]
            v = v["value"] if v["status"] == "available" else None
        elif (type(v) in (int, float) and k != "case") or (
            v is None and k in residual_keys
        ):
            unit = next(
                (
                    u
                    for u in ("mm", "Pa", "K", "W", "kg", "m3", "m")
                    if k.endswith("_" + u)
                ),
                "1",
            )
        else:
            continue
        limit = (limits or {}).get(keys.get(k))
        if k == "Q_W" and "Q_W" in (limits or {}):
            limit = limits["Q_W"]
        residual = None
        if limit and number(v) is not None:
            if isinstance(native, dict) and k in residual_keys:
                residual = number(native.get(residual_keys[k]))
            else:
                residual = 1 - v / limit if k.startswith("Q") else v / limit - 1
        result.append(metric(k, v, unit, limit, residual))
    return result


def mark(**flags):
    return dict(
        dict(
            feasible=None,
            coarse_front=False,
            formal_front=False,
            verified_front=False,
            recommended=False,
            formal_eligible=None,
            exploration_eligible=None,
            check=None,
        ),
        **flags,
    )


def make_row(i, raw, label, topo, status, props, flags, params, reason=None, rank=None):
    domain = [number(params.get(k), True) for k in ("L_dom_m", "H_dom_m", "Lz_m")]
    return dict(
        key=dict(index=i, row_sha256=digest(raw)),
        label_zh=label,
        status=status,
        topology=topo,
        domain_mm=[x * 1000 for x in domain] if all(domain) else None,
        L_mm=number(params.get("L_cell_mm"), True),
        t_mm=number(params.get("t_wall_mm"), True),
        volume_m3=number(props.get("envelope_volume_m3"), True),
        mass_kg=number(props.get("core_mass_kg"), True),
        dp_hot_frac=number(props.get("dP_hot_max_frac"), True),
        dp_cold_frac=number(props.get("dP_cold_max_frac"), True),
        rank=rank,
        mark=flags,
        reason_zh=reason,
    )


def detail(row, verify=False, params=None):
    return dict(
        row=row,
        params=metrics(params),
        rounded_params=[],
        metrics=[],
        choices=[],
        verify=available(verify),
        flip_reasons_zh=[],
        rounding_applied=None,
        low_re_share=[None, None],
        warnings_zh=[],
    )


def add_evidence(
    d,
    cid,
    grid,
    variant,
    shape,
    values,
    limits=None,
    eligible=None,
    case=None,
    result=None,
    choice=True,
    load=True,
    export=True,
    evidence=None,
    exploration=None,
):
    d["metrics"].append(
        dict(
            condition_id=cid,
            grid=grid,
            variant=variant,
            shape=shape,
            case_id=case,
            result_id=result,
            eligible=eligible,
            metrics=metrics(values, limits),
            reasons_zh=[] if choice else ["未完成核查或无有效结果。"],
        )
    )
    if evidence is not None:
        from tm1.preprocess.desktop_hx import _verify_seal
        _verify_seal(evidence)
        summary = dict(condition_id=cid, grid=grid, variant=variant,
                       calibration_evidence=evidence["overall"], exploration_eligible=exploration)
        d["row"].setdefault("calibration", []).append(summary)
        d["metrics"][-1].update(calibration_evidence=evidence, exploration_eligible=exploration)
    if choice:
        d["choices"].append(
            dict(
                pick=dict(
                    key=d["row"]["key"], condition_id=cid, grid=grid, variant=variant
                ),
                load=available(load),
                export=available(export),
            )
        )


def empty_view(original):
    return dict(
        input=original,
        conditions=[],
        search=(original or {}).get("search"),
        recommendation_revision=None,
        track=None,
        coverage=None,
        verified_scope=None,
        counts=dict(total=0, usable=0, feasible=None, failed=0, front=0, checked=0),
        axes=None,
        points=[],
        front_order=[],
        verified_order=[],
        details=[],
        warnings_zh=[],
    )


def quick_view(folder, original, task):
    from tm1.applications.design import record, select
    from tm1.applications.design.report import cid

    report = record.read(folder / record.FILE_NAME)
    rows = report["rows"]
    designs = [record.design(row) for row in rows]
    valid = [i for i, d in enumerate(designs) if d.feasible and not report["partial"]]
    tags = select.pareto_tags([designs[i] for i in valid])
    view = empty_view(original)
    cases = {str(c["case"]): c for c in original["cases"]}
    checked = report.get("verification_3d")
    candidates = {}
    if checked:
        if original.get("evaluation") == "full_3d":
            from tm1.applications.design.report import match_full_3d_candidates

            candidates = match_full_3d_candidates(designs, checked)
            if candidates is None:
                reject("evidence_invalid")
        else:
            (candidate,) = checked["candidates"]
            selected = task["key"]["index"]
            if candidate["config_id"] != cid(designs[selected]):
                reject("evidence_invalid")
            candidates[selected] = candidate
        view.update(
            track=checked["recommendation_track"],
            coverage="complete" if set(valid) <= candidates.keys() else "partial",
            verified_scope="checked_subset_only",
        )
    view.update(
        conditions=list(cases),
        warnings_zh=[
            "搜索未完成，保留已计算候选。"
            if report["partial"]
            else "筛选结果不代表已完成物理验证。"
        ],
    )
    view["counts"].update(
        total=len(rows),
        usable=len(valid),
        feasible=len(valid),
        failed=len(rows) - len(valid),
        checked=len(candidates),
    )
    ranks = {}
    for name, attr in [
        ("volume", "V"),
        ("mass", "weight"),
        ("dp_hot", "dP_hot_max"),
        ("dp_cold", "dP_cold_max"),
    ]:
        ids = [i for i in valid if number(getattr(designs[i], attr), True)]
        ranks[name] = {
            idx: j + 1
            for j, idx in enumerate(
                sorted(ids, key=lambda i: getattr(designs[i], attr))
            )
        }
    for i, (raw, d) in enumerate(zip(rows, designs)):
        rank = dict(
            {k: v.get(i) for k, v in ranks.items()},
            best=ranks["volume"].get(i) == 1,
            tags=tags.get(id(d), []),
        )
        params = dict(
            L_dom_m=d.Lx,
            H_dom_m=d.s,
            Lz_m=d.height or d.s,
            L_cell_mm=d.l,
            t_wall_mm=d.t,
        )
        flags = mark(feasible=d.feasible)
        chosen = i in candidates
        if original.get("desktop_hx_v1"):
            flags.update(formal_eligible=False, exploration_eligible=i in valid)
        if chosen:
            candidate = candidates[i]
            track = candidate["track"]
            check = {
                "formal": "passed_formal",
                "exploration": "passed_exploration",
            }.get(track, "flipped" if candidate["fine_flip_reasons"] else "not_run")
            flags.update(
                recommended=(checked["recommended"] or {}).get("config_id") == candidate["config_id"],
                formal_eligible=track == "formal",
                exploration_eligible=track == "exploration",
                check=check,
            )
        row = make_row(
            i,
            raw,
            candidates[i]["config_id"] if chosen else cid(d),
            d.topo,
            "partial"
            if report["partial"]
            else ("completed" if d.feasible else "rejected"),
            dict(raw, core_mass_kg=d.weight, envelope_volume_m3=d.V),
            flags,
            params,
            None if d.feasible else str(d.reason or "未满足筛选条件。")[:240],
            rank if i in valid else None,
        )
        dto = detail(row, i in valid and not checked, params)
        if not checked or chosen:
            for c in raw["percase"]:
                name = str(c["case"])
                add_evidence(
                    dto,
                    name,
                    "screening",
                    "screening",
                    None,
                    c,
                    cases[name],
                    d.feasible,
                    choice=i in valid and not checked,
                    evidence=(c.get("run_status") or {}).get("calibration_evidence"),
                    exploration=i in valid if original.get("desktop_hx_v1") else None,
                )
        if chosen:
            dto["flip_reasons_zh"] = (
                ["粗细网格结论发生变化。"] if candidate["fine_flip_reasons"] else []
            )
            for g in ("coarse", "fine"):
                for c in candidate[g + "_conditions"]:
                    name = str(c["case"])
                    add_evidence(
                        dto,
                        name,
                        g,
                        "verified",
                        [c["grid"]["N" + a] for a in "xyz"],
                        c["metrics"],
                        cases[name],
                        c["eligibility"].get("design_eligible"),
                        c["case_id"],
                        c["result_id"],
                        c["status"] == "completed" and bool(c.get("artifacts")) and d.feasible,
                        evidence=c["eligibility"].get("calibration_evidence"),
                        exploration=c["eligibility"].get("exploration_eligible"),
                    )
        view["details"].append(dto)
    return view


def axes(report):
    def axis(key, label, unit="1", better="min"):
        return dict(key=key, label_zh=label, unit=unit, better=better)

    mode = report.get(
        "objective_mode",
        "min_mass" if report.get("mass_requirements") else "pareto_q_dp",
    )
    param = report["format"] == "optimization_parametric_v1"
    if mode == "pareto_q_dp":
        if not param:
            return [
                axis("pressure_ratio", "相对基准压降比"),
                axis("heat_gain_percent", "换热增益", "%", "max"),
            ]
        req = report["parametric_requirements"]
        return [
            axis("R", "最大归一化芯体压降"),
            axis(
                "U",
                "冷侧换热达标比" if req["has_q_min"] else "冷侧换热量",
                "1" if req["has_q_min"] else "W",
                "max",
            ),
        ]
    return [
        axis("max_violation", "最大约束违反度" if param else "最不利约束残差"),
        axis("core_mass_kg", "芯体质量", "kg")
        if mode == "min_mass"
        else axis("envelope_volume_m3", "包络体积", "m³"),
    ]


def xy(obj, ax):
    if not obj:
        return None
    x, y = [obj.get(a["key"]) for a in ax]
    if x is None and ax[0]["key"] == "max_violation" and y is not None:
        x = max(
            (
                v
                for k, v in obj.items()
                if k != "core_mass_kg" and number(v) is not None
            ),
            default=None,
        )
    return dict(x=x, y=y) if number(x) is not None and number(y) is not None else None


def layer_mark(
    obj,
    summary,
    *,
    front=False,
    formal_front=False,
    exploration_front=False,
    feasible=None,
):
    if not obj:
        return None
    summary = summary or {}
    return dict(
        feasible=obj.get("feasible", feasible),
        formal_eligible=summary.get("formal_eligible"),
        exploration_eligible=summary.get("exploration_eligible"),
        front=front,
        formal_front=formal_front,
        exploration_front=exploration_front,
    )


def live(report):
    ax = axes(report)
    front = set(audited_continuous_data(report).front if report.get("format") == "optimization_v1"
                else report["pareto_indices"])
    return dict(
        axes=ax,
        points=[
            dict(
                index=r["index"],
                xy=xy(r.get("objectives"), ax),
                feasible=r.get("feasible"),
                front=r["index"] in front,
            )
            for r in report["history"]
        ],
    )


def batch_conditions(folder, rel):
    directory = folder / relative(rel)
    batch = read_json(directory / "batch.json")
    for j, r in enumerate(batch["conditions"], 1):
        if r["status"] != "completed":
            continue
        sub = r["directory"]
        if not re.fullmatch(rf"condition_{j:03d}(?:_resume_[0-9]{{3,}})*", sub):
            reject("evidence_invalid")
        for key, name in [
            ("case_file", "case.yaml"),
            ("result_file", "run/results.h5"),
            ("metrics_file", "run/metrics.json"),
        ]:
            if relative(r[key]) != Path(sub) / name:
                reject("evidence_invalid")
        case_dir = directory / sub
        run = case_dir / "run"
        metrics_doc = read_json(run / "metrics.json")
        yield (
            r,
            (case_dir, run, r["case_id"], metrics_doc["source_result_id"]),
            metrics_doc,
        )


def _adjoint_view(folder, original, state):
    from .adjoint_study import ROLES, checked_report

    report = checked_report(folder, original, state)
    cert = report["certification"]
    view = empty_view(original)
    view.update(conditions=["base"], mode="adjoint_q_dp", certification=cert, budget=report["budget"],
                termination=report["termination"], reason=report["reason"], restart_count=report["restart_count"],
                curvature_reset=report["curvature_reset"], selected_index=report["selected_index"],
                last_committed_seq=len(report["history"]), trace_sha256=report["trace_sha256"])
    for index, role in enumerate(ROLES):
        item = report["official"][role]
        if item is None:
            continue
        eligible = item["qualification"]["design"]["eligible"]
        row = make_row(index, {k: v for k, v in item.items() if k != "row_sha256"},
                       ("基线 · 原网格官方复算", "候选 · 原网格官方复算")[index],
                       original["topology"], "completed", {}, mark(formal_eligible=eligible),
                       item["config"]["geometry"])
        row.update(role=role, source="official", source_step=item["source_step"], states=cert["states"],
                   config_sha256=item["config_sha256"], control_sha256=item["control_sha256"],
                   sampled_sha256=item["sampled_sha256"], result_id=item["result_id"])
        d = detail(row)
        d.update(certification=cert, qualification=item["qualification"], smoothness_checks=item["smoothness"],
                 inlet_mass_kg_s=item["inlet_mass_kg_s"], inlet_velocity_m_s=item["inlet_velocity_m_s"])
        if role == "candidate":
            d["quality"] = report["quality"]
        values = {f"{name}_{item['units'][name]}": value for name, value in item["metrics"].items()}
        can_preview = role == "candidate" and cert["handoff_if_qc_passes"] != "disabled"
        add_evidence(d, "base", "coarse", "field", item["actual_grid"], values, eligible=eligible,
                     case=item["case_id"], result=item["result_id"], export=can_preview,
                     evidence=item["calibration_evidence"])
        d["choices"][0].update(read=available(), handoff=cert["states"]["handoff"])
        view["details"].append(d)
    view["counts"].update(total=len(view["details"]), usable=len(view["details"]))
    return view


def optimization_view(folder, original, state):
    if original["kind"] == "adjoint":
        return _adjoint_view(folder, original, state)
    from .pareto_io import audited_parametric_data

    report = read(folder / "optimization.json", 256 * 1024**2)
    if original["kind"] not in ("parametric", "continuous"):
        reject("evidence_invalid")
    param = original["kind"] == "parametric"
    if state != report["status"] or report["format"] != (
        "optimization_parametric_v1" if param else "optimization_v1"
    ):
        reject("evidence_invalid")
    if param:
        frozen = read(folder / "optimization-input.json")
        if any(report.get(k) != v for k, v in frozen.items() if k != "initial_design_policy"):
            reject("evidence_invalid")
        audit, rec = audited_parametric_data(report, folder)
        history, front = report["history"], rec.get("coarse_pareto_indices", report["pareto_indices"])
    else:
        selection = audited_continuous_data(report, folder, original=original, read_input=read)
        history, front = selection.history, selection.front
        audit, rec = {}, {}
    view = empty_view(original)
    ax = axes(report)
    view.update(
        conditions=[c["condition_id"] for c in report["conditions"]],
        axes=ax,
        recommendation_revision=report.get("recommendation_revision"),
    )
    certificates = []
    if "smoothness" in report:
        view.update(smoothness=report["smoothness"], proposal_policy=report["proposal_policy"])
        certificates = list(report["gradient_sampling"]["seeded_checks"])
        if report["method"] != "sobol":
            for batch in report["proposals"]:
                certificates.extend(batch["smoothness_checks"])
    if param:
        view.update(
            track=rec["recommendation_track"],
            coverage=rec["verification_coverage"],
            verified_scope="checked_subset_only",
        )
    checks = report.get("continuous_checks", {})
    verified = rec.get("verified_pareto_indices", [])
    for i, cand in enumerate(history):
        if cand["index"] != i or cand["directory"] != f"design_{i:04d}":
            reject("evidence_invalid")
        complete = cand["status"] == "completed"
        ok = complete and state == "completed"
        fc = audit.get("audited_fine_checks", {}).get(i) or checks.get(str(i)) or {}
        rnd = fc.get("rounding") or {}
        coarse = audit["audited_coarse_evidence"].get(i) if param and complete else cand
        if coarse is None:
            reject("evidence_invalid")
        obj = coarse.get("objectives") or {}
        raw = layer_mark(
            obj if complete else None,
            coarse.get("stage_summary"),
            feasible=None if param else cand.get("feasible"),
            front=i in front,
            formal_front=i in rec.get("formal_coarse_pareto_indices", []),
            exploration_front=i in rec.get("exploration_coarse_pareto_indices", []),
        )
        rounded_obj = rnd.get("rounded_coarse_objectives")
        fine_obj = fc.get("fine_objectives")
        fine_checks = fc.get("fine_constraint_checks")
        # Continuous mass checks store feasibility per condition.
        fine_feasible = (
            all(c["feasible"] for c in fine_checks.values())
            if not param and fine_checks
            else None
        )
        marks = dict(
            raw=raw,
            rounded=layer_mark(rounded_obj, fc.get("coarse_summary")),
            fine=layer_mark(
                fine_obj,
                fc.get("fine_summary"),
                front=i in verified,
                formal_front=i in rec.get("formal_verified_pareto_indices", []),
                exploration_front=i
                in rec.get("exploration_verified_pareto_indices", []),
                feasible=fine_feasible,
            ),
        )
        flags = mark(
            feasible=raw and raw["feasible"],
            coarse_front=i in front,
            formal_front=i in rec.get("formal_coarse_pareto_indices", []),
            verified_front=i in verified,
            recommended=i in rec.get("recommended_indices", []),
            formal_eligible=raw and raw["formal_eligible"],
            exploration_eligible=raw and raw["exploration_eligible"],
            check="recomputed"
            if str(i) in checks
            else rec.get("point_statuses", {}).get(i),
        )
        params = cand.get("params") or {}
        row = make_row(
            i,
            cand,
            f"方案 {i + 1}",
            original["topology"],
            "completed"
            if complete
            else ("failed" if cand["status"] == "failed" else "partial"),
            obj,
            flags,
            params,
            None if complete else "当前方案未完成或未通过物理检查。",
        )
        dto = detail(
            row,
            ok and not fc and (param or (report["dimension"] == 3 and i in front)),
            params,
        )
        if certificates:
            dto["smoothness_checks"] = certificates[i]
        if rnd:
            dto.update(
                rounding_applied=rnd.get("applied"),
                rounded_params=metrics(rnd.get("rounded_params")),
            )
        for reason in fc.get("flip_reasons") or []:
            dto["flip_reasons_zh"].append(
                "粗细网格指标差异超过容差。"
                if "diff_exceeds" in reason
                else "精细复核后约束或资格发生变化。"
            )
        if str(i) in checks:
            dto["warnings_zh"].append("连续场三维复算未参与参数化推荐。")
            dto["params"].extend(
                metric("delta_" + a["key"], fc["delta"][a["key"]], a["unit"])
                for a in ax
                if a["key"] in fc["delta"]
            )
        low = (
            (fc.get("low_re_heat_share") or {}).get("fine_max")
            or (coarse.get("stage_summary") or {}).get("low_re_heat_share_max")
            or {}
        )
        dto["low_re_share"] = [low.get(s) for s in "AB"]
        view["points"].append(
            dict(
                key=row["key"],
                mark=flags,
                raw=xy(obj, ax) if complete else None,
                rounded=xy(rounded_obj, ax),
                fine=xy(fine_obj, ax),
                layers=marks,
            )
        )
        layers = [
            (
                "coarse",
                "raw" if param else "field",
                cand["directory"],
                coarse.get("constraint_checks"),
            )
        ]
        if rnd.get("coarse_rounded_directory"):
            layers.append(
                (
                    "coarse",
                    "rounded",
                    rnd["coarse_rounded_directory"],
                    rnd.get("rounded_coarse_constraint_checks"),
                )
            )
        if fc.get("directory") and fc.get("fine_objectives"):
            layers.append(
                (
                    "fine",
                    "rounded" if param else "field",
                    fc["directory"],
                    fc.get("fine_constraint_checks"),
                )
            )
        for grid, variant, rel, checks_by_id in layers if complete else []:
            for r, artifact, raw in batch_conditions(folder, rel):
                name = r["condition_id"]
                values = (checks_by_id or {}).get(name) or raw["metrics"]
                limits = (
                    (
                        original.get("parametric_requirements")
                        or original.get("mass_requirements")
                        or {}
                    )
                    .get("conditions", {})
                    .get(name)
                )
                shape = (
                    fc.get("fine_grid")
                    if grid == "fine"
                    else [original["base"]["config"]["solver"]["N" + a] for a in "xyz"]
                )
                add_evidence(
                    dto,
                    name,
                    grid,
                    variant,
                    shape,
                    values,
                    limits,
                    r.get("eligibility", {}).get("design_eligible"),
                    artifact[2],
                    artifact[3],
                    choice=ok and (param or i in front),
                    evidence=(r.get("eligibility") or {}).get("calibration_evidence"),
                    exploration=(r.get("eligibility") or {}).get("exploration_eligible"),
                    export=(
                        i in front
                        or i in verified
                        or flags["recommended"]
                        or grid == "fine"
                    )
                    and (param or cand.get("feasible") is not False),
                )
        if row.get("calibration"):
            if not param:
                eligible = all(c["exploration_eligible"] is True for c in row["calibration"] if c["grid"] == "coarse")
                flags.update(formal_eligible=False, exploration_eligible=eligible)
                marks["raw"].update(formal_eligible=False, exploration_eligible=eligible)
            view["points"][-1]["calibration"] = [
                dict(condition_id=c["condition_id"], grid=c["grid"], variant=c["variant"],
                     evidence_sha256=c["calibration_evidence"]["evidence_sha256"], exploration_eligible=c["exploration_eligible"])
                for c in row["calibration"]]
        view["details"].append(dto)
    for name, indices, layer in [
        ("front_order", front, "raw"),
        ("verified_order", verified, "fine"),
    ]:
        if ax[0]["key"] == "max_violation":
            continue
        view[name] = sorted(
            [i for i in indices if view["points"][i][layer]],
            key=lambda i: view["points"][i][layer]["x"],
        )
    if report.get("stop_reason") == "mass_lower_bound":
        view["warnings_zh"].append("已达到芯体质量下界，优化提前结束。")
    if state == "paused":
        view["warnings_zh"].append("优化已暂停，结果仅供查看。")
    view["counts"].update(
        total=len(history),
        usable=report["n_usable"],
        failed=sum(r["status"] == "failed" for r in history),
        feasible=sum(r.get("feasible") is True for r in history)
        if param or report.get("mass_requirements")
        else None,
        front=len(front),
        checked=len(audit.get("audited_fine_checks", {})) + len(checks),
    )
    return view
