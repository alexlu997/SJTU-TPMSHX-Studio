"""Check the closed desktop study protocol before dispatch."""

import json
import math
from pathlib import Path
import re
import struct
from uuid import UUID

from tm1.applications.protocol.framing import ProtocolError

CONTRACT = "tm1.desktop-study/1"
SCHEMA = json.loads(
    Path(__file__).with_name("study_v1.json").read_text(encoding="utf-8")
)
ADJOINT_REPORT_FORMAT = "optimization_adjoint_v1"
ADJOINT_STAGES = tuple(SCHEMA["AdjointStage"].split("|"))
ADJOINT_CERTIFICATION_STATES = {
    name: tuple(values.split("|")) for name, values in SCHEMA["AdjointStates"].items()
}
LIMITS = dict(
    max_export_points=1_000_000,
    quick_combinations=1024,
    design_budget=1024,
    conditions=4,
    control_axis=32,
    decision_dim=1024,
    adjoint_max_cells=3456,
    adjoint_max_flow_dof_per_side=14_000,
    adjoint_max_total_dof=38_000,
    adjoint_max_steps=20,
    adjoint_max_evaluations=128,
    adjoint_trace_page_limit=64,
)
ADJOINT_DEFAULTS = dict(
    grid=[12, 8, 8],
    inlet_mode="mass",
    field_spec=dict(
        n_ctrl_x=4, n_ctrl_y=4, n_ctrl_z=4, symmetric_y=False, spline_order=1,
        L_bounds=[7.02, 7.60], t_bounds=[0.405, 0.499],
    ),
    smoothness=dict(kind="spline_gradient_v1", max_grad_L=0.035, max_grad_t=0.005),
    adjoint=dict(
        initial_mm=[7.251, 0.48], min_wall_mm=0.405, filter_radius_m=[0.008, 0.006],
        smooth_weight=0.002, penalty=2, pressure_factor=[1, 1], steps=3,
        max_evaluations=32, branch_policy="reject", qc="on_demand",
    ),
)
MESSAGES = dict(
    invalid="请核对输入、单位及字段范围。",
    nonsmooth="伴随求导遇到非光滑分支。",
    unsupported="此构型不支持该操作。",
    adjoint_unsupported="当前计算服务不支持此伴随研究操作。",
    research_ack_required="请单独确认设计资格拒绝原因及研究级实验交接限制。",
    handoff_disabled="当前方案不满足交接条件，请核对官方复算、设计资格和几何检查结果。",
    missing_dependency="缺少离线优化依赖，请安装完整版本或明确选择 Sobol 采样。",
    busy="计算资源正在使用，请稍后重试。",
    stale_revision="研究结果已更新，请刷新后重新选择方案。",
    stale_source="来源已变化，请重新选择。",
    request_conflict="请求编号已用于其他操作。",
    action_unsupported="当前阶段不支持该操作。",
    not_found="未找到指定研究或任务。",
    not_ready="研究尚未完成核验。",
    build_changed="求解器或优化依赖已变化，请新建研究。",
    capacity="当前计算资源或请求预算不足。",
    evidence_invalid="研究证据缺失或校验失败，请重新核对。",
    point_limit="采样点数超过一百万。",
    depth_required="二维构型需要正的建模拉伸深度。",
    path_denied="文件位置或类型不符合要求。",
    disk_full="磁盘可用空间不足。",
    io="读写研究文件失败。",
    publish_unknown="发布结果待核对，请勿重复导出。",
    engine_untrusted="无法验证 nTop 程序或版本，请检查安装来源。",
    engine_unavailable="找不到可用的 nTop 程序，请检查安装和许可证。",
    template_missing="未找到所选构型的模板，请检查模板目录。",
    template_mismatch="模板与批准的版本不符，请重新检查。",
    schema_mismatch="模板输入或输出与批准的格式不符。",
    credential_required="请在本机凭据窗口重新输入工位凭据。",
    untrusted_transport="工位连接不符合安全要求，请核对地址和证书。",
    remote_unreachable="无法连接原工位，请先核对上次结果。",
    submit_unknown="提交结果待工位核对，请勿再次提交。",
    cancel_unknown="工位尚未确认停止，请核对原作业。",
    cancelled="已取消建模。",
    save_cancelled="工位已完成，本机已取消保存。",
    download_pending="工位已完成，尚未保存。请继续下载原作业。",
    build_timeout="建模超时，请核对许可证和原作业。",
    output_invalid="建模输出未通过完整性校验。",
    volume_failed="体积或闭合误差未通过检查，未发布模型。",
    probe_failed="探针结果未通过检查，未发布模型。",
    internal="研究任务失败，请检查输入和研究记录。",
)


def problem(code, field=None, revision=None):
    return dict(
        code=code,
        message_zh=MESSAGES[code],
        field=field,
        current_revision=revision,
        retryable=code
        in ("busy", "stale_revision", "stale_source", "not_ready", "disk_full"),
    )


def nonsmooth_problem(details):
    """Render only the bounded physical diagnostics from a solver or DF failure."""
    validate(details, "AdjointNonsmooth", "nonsmooth")
    stage = {"geometry": "几何代理", "flow": "流动残差", "thermal": "温度重构",
             "enthalpy": "焓重构", "replay": "物理回放"}[details["stage"]]
    side = details.get("side")
    text = f"{stage}阶段" + (f" {side} 侧" if side else "") + f"在 {details['branch']} 遇到非光滑分支"
    if "active_margin" in details:
        text += f"，活动裕量 {details['active_margin']:.4g}"
    if "flux_kg_s" in details:
        text += f"，面通量 {details['flux_kg_s']:.4g} kg/s"
    if details["stage"] == "geometry":
        text += (f"，{details['axis']} 距节点 {details['node_distance_mm']:.4g} mm，"
                 f"影响 {details['affected_cells']} 个单元，{details['coefficient']} 左右偏导数"
                 f" {details['left_derivative']:.5g} 和 {details['right_derivative']:.5g}"
                 f"（跳变 {details['jump']:.5g}）")
    text += "。未返回梯度。"
    if details["branch_policy"] == "reject":
        text += "当前策略为严格拒绝，如需单侧导数请显式选择单侧分支策略。"
    return dict(problem("nonsmooth"), nonsmooth=details, message_zh=text)


class NonsmoothError(RuntimeError):
    """Stop differentiation at a physical or geometric kink."""

    code = "nonsmooth"

    def __init__(self, **details):
        self.details = details
        super().__init__("nonsmooth: " + nonsmooth_problem(details)["message_zh"])


def reject(code="invalid", field=None, revision=None):
    err = problem(code, field, revision)
    raise ProtocolError(-32000, "study." + code, err["message_zh"], study=err)


def is_id(x):
    try:
        return isinstance(x, str) and str(UUID(x)) == x and UUID(x).version == 4
    except ValueError:
        return False


def validate(value, spec, path):
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            reject(field=path)
        fields = spec.copy()
        while tag := next((k for k in fields if k.startswith("@")), None):
            key = tag[1:].removesuffix("?")
            if tag.endswith("?") and key not in value:
                fields.update(fields.pop(tag)[""])
                continue
            pick = value.get(key)
            choices = fields.pop(tag)
            if not isinstance(pick, str) or not pick or pick not in choices:
                reject(field=path + "." + key)
            fields.update(choices[pick])
            fields[key] = "=" + pick
        if set(value) - {k.removesuffix("?") for k in fields}:
            reject(field=path)
        for name, sub in fields.items():
            key = name.removesuffix("?")
            if key in value:
                validate(value[key], sub, path + "." + key)
            elif name == key:
                reject(field=path + "." + key)
        return
    if spec in SCHEMA:
        if spec in ("Task", "ResearchSave") and isinstance(value, dict) and "research_handoff" in value:
            ack = value.get("research_acknowledgment_sha256")
            if (value["research_handoff"] is not True or not ack
                    or ack == value.get("confirmed_warning_sha256")
                    or ack != research_acknowledgment_sha256(value.get("plan_sha256"))):
                reject("research_ack_required", path + ".research_acknowledgment_sha256")
        return validate(value, SCHEMA[spec], path)
    if spec.endswith("?"):
        if value is not None:
            validate(value, spec[:-1], path)
        return
    if spec.startswith("Map:"):
        if not isinstance(value, dict) or not 1 <= len(value) <= 4:
            reject(field=path)
        for k, v in value.items():
            validate(k, "Name", path)
            validate(v, spec[4:], path + "." + k)
        return
    if spec in ("Grid", "Range") or spec.endswith("[]"):
        if not isinstance(value, list) or not 1 <= len(value) <= 1024:
            reject(field=path)
        if spec == "Grid" and len(value) != 3 or spec == "Range" and len(value) != 2:
            reject(field=path)
        for i, v in enumerate(value):
            validate(v, {"Grid": "N", "Range": "F"}.get(spec, spec[:-2]), f"{path}.{i}")
        return
    if spec == "Case":
        from .case_config import decode_desktop_config, require_executable

        try:
            if isinstance(value, dict) and (value.get("flags") or {}).get("desktop_hx_v1"):
                require_executable(value)
                zones = value.get("zones", {})
                if zones.get("enabled"):
                    f = zones["config"]
                    if len(f["x_decision"]) > LIMITS["decision_dim"] or max(f.get("n_ctrl_" + k, 1) for k in "xyz") > LIMITS["control_axis"]:
                        reject("capacity", path)
            else:
                decode_desktop_config(value)
        except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
            reject(field=path)
        return
    if spec in ("N", "I", "Version"):
        ok = (
            type(value) is int
            and (spec != "I") <= value <= 2**53 - 1
            and (spec != "Version" or value == 1)
        )
    elif spec in ("P", "F"):
        ok = (
            type(value) in (int, float)
            and math.isfinite(value)
            and (spec == "F" or value > 0)
        )
    elif spec == "Nil":
        ok = value is None
    elif spec == "B":
        ok = type(value) is bool
    elif spec == "ID":
        ok = is_id(value)
    elif spec == "H":
        ok = isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
    elif spec in ("Name", "S"):
        ok = (
            isinstance(value, str)
            and 1 <= len(value) <= (64 if spec == "Name" else 240)
            and value.strip() == value
            and value.isprintable()
            and not set(value) & set("/\\")
            and value not in ("__proto__", "constructor", "prototype", ".", "..")
        )
    else:
        ok = value in spec.removeprefix("=").split("|")
    if not ok:
        reject(field=path)


def desktop_frames(reader):
    """Reject duplicate keys before the desktop decoder discards them."""
    from tm1.applications.protocol.framing import MAX_FRAME, _finite, _integer
    from .study_security import unique

    buffer = bytearray()
    while chunk := reader.read(65536):
        buffer.extend(chunk)
        del chunk
        while len(buffer) >= 4:
            (size,) = struct.unpack_from(">I", buffer)
            if size > MAX_FRAME or not size:
                raise ProtocolError(-32600, "protocol.bad_frame", "帧长度无效。")
            if len(buffer) < size + 4:
                break
            raw = bytes(buffer[4 : 4 + size])
            del buffer[: 4 + size]
            try:
                message = json.loads(
                    raw.decode("utf-8"),
                    object_pairs_hook=unique,
                    parse_int=_integer,
                    parse_float=_finite,
                    parse_constant=_finite,
                )
                del raw
                yield message
            except (ValueError, RecursionError):
                try:
                    envelope = json.loads(raw.decode("utf-8"))
                    if isinstance(envelope, dict) and str(
                        envelope.get("method")
                    ).startswith("study."):
                        message = dict(
                            jsonrpc="2.0",
                            id=envelope.get("id"),
                            method=envelope["method"],
                            params=dict(request=None),
                        )
                        del envelope, raw
                        yield message
                        continue
                except (ValueError, RecursionError):
                    pass
                raise ProtocolError(
                    -32700, "protocol.bad_frame", "请求包含重复字段或无效数值。"
                ) from None
    if buffer:
        raise ProtocolError(-32600, "protocol.bad_frame", "帧数据不完整。")


def validate_request(method, req):
    if not isinstance(req, dict):
        reject()
    try:
        if (
            len(
                json.dumps(
                    req, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode()
            )
            > 256 * 1024
        ):
            reject("capacity")
        if method.removeprefix("study.") in SCHEMA["HarnessRequest"]["@op"]:
            validate(req, "HarnessRequest", "request")
            if method != "study." + req["op"]:
                reject()
            if "task" in req:
                report_task(req["task"])
            return
        if method.removeprefix("study.") in SCHEMA["DesignRead"]["@op"]:
            validate(req, "DesignRead", "request")
            if method != "study." + req["op"]:
                reject()
            if "options" in req:
                fields = req["options"]["fields"]
                if len(set(fields)) != len(fields):
                    reject(field="request.options.fields")
            return
        if method == "study.ntop_bind":
            from .ntop_build import validate_binding

            validate_binding(req)
            return
        if method == "study.ntop_recover":
            if req.get("action") in ("fetch", "cancel") and "recovery_id" in req:
                validate(req, dict(SCHEMA["NtopRecover"], recovery_id="ID"), "request")
            else:
                validate(req, "NtopRecover", "request")
            return
        if method == "study.ntop_publish_ack":
            validate(req, "BuildAck", "request")
            for key in ("provenance_sha256", "receipt_sha256", "tree_sha256"):
                if (req[key] is not None) != (req["outcome"] == "published"):
                    reject(field="request." + key)
            return
        if method == "study.publish_ack":
            validate(req, "Ack", "request")
            return
        validate(req, "Request", "request")
        op = req["op"]
        if method != "study." + op or req.get("limit", 1) > (
            50 if op == "list" else 100
        ):
            reject()
        if op == "submit":
            _task(req["task"])
        if op == "trace":
            if ("job" in req) == ("ref" in req):
                reject(field="request.job")
            if req["limit"] > LIMITS["adjoint_trace_page_limit"]:
                reject(field="request.limit")
        if op == "open_design" and "screening" in (req["pick"]["grid"], req["pick"]["variant"]):
            reject("unsupported", "request.pick")
    except ProtocolError:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError, KeyError):
        reject()


def report_task(task):
    kind = task["kind"]
    if kind not in ("quick", "parametric", "continuous", "adjoint", "fine", "quick_verify", "preview"):
        reject()
    if kind == "preview" and (task["source"]["kind"] != "candidate"
                              or task["sample"].get("route") != "phase_v2"):
        reject()
    if kind == "quick" and (not task.get("desktop_hx_v1") or task["based_on_sha256"] is not None):
        reject()
    if "base" in task and not task["base"]["config"]["flags"].get("desktop_hx_v1"):
        reject()
    _task(task)


def _adjoint_grid(grid, field):
    dims = [field.get("n_ctrl_" + axis, 0) for axis in "xyz"]
    if min(dims) < 2 or field["symmetric_y"] or field["spline_order"] != 1:
        reject(field="task.field_spec")
    if math.prod(grid) > LIMITS["adjoint_max_cells"]:
        reject("capacity", "task.base.config.solver")
    if (max(dims) > LIMITS["control_axis"] or 2 * math.prod(dims) > LIMITS["decision_dim"]
            or any(n > cells for n, cells in zip(dims, grid, strict=True))):
        reject("capacity", "task.field_spec")


def validate_adjoint_resources(field_spec, actual_grid, flow_dof_per_side, total_dof):
    """Check the prepared grid and the native counts before factorization."""
    validate(field_spec, "FieldSpec", "task.field_spec")
    validate(actual_grid, "Grid", "actual_grid")
    _adjoint_grid(actual_grid, field_spec)
    validate(flow_dof_per_side, "N[]", "flow_dof_per_side")
    validate(total_dof, "N", "total_dof")
    if len(flow_dof_per_side) != 2:
        reject(field="flow_dof_per_side")
    if max(flow_dof_per_side) > LIMITS["adjoint_max_flow_dof_per_side"]:
        reject("capacity", "flow_dof_per_side")
    if total_dof > LIMITS["adjoint_max_total_dof"]:
        reject("capacity", "total_dof")


def _adjoint(t):
    from tm1.applications.optimization.field_smoothness import normalize_smoothness
    from tm1.model_configs.df_domain import TRAIN_L, TRAIN_T

    cfg, field, settings = t["base"]["config"], t["field_spec"], t["adjoint"]
    if cfg["geometry"]["tpms"] != t["topology"] or cfg["geometry"].get("delta_levelset", 0) != 0:
        reject(field="task.base.config.geometry")
    _adjoint_grid([cfg["solver"]["N" + axis] for axis in "xyz"], field)
    try:
        normalize_smoothness(t["smoothness"])
    except ValueError:
        reject(field="task.smoothness")
    if min(settings["filter_radius_m"]) <= 0:
        reject(field="task.adjoint.filter_radius_m")
    if min(settings["pressure_factor"]) < 1:
        reject(field="task.adjoint.pressure_factor")
    if settings["smooth_weight"] < 0:
        reject(field="task.adjoint.smooth_weight")
    if settings["steps"] > LIMITS["adjoint_max_steps"]:
        reject("capacity", "task.adjoint.steps")
    if not settings["steps"] < settings["max_evaluations"] <= LIMITS["adjoint_max_evaluations"]:
        reject("capacity", "task.adjoint.max_evaluations")
    length, wall = settings["initial_mm"]
    lo, hi = field["L_bounds"]
    if not TRAIN_L[0] <= lo < length < hi <= TRAIN_L[1]:
        reject(field="task.field_spec.L_bounds")
    lo, hi = field["t_bounds"]
    if lo <= 0 or not TRAIN_T[0] <= max(lo, settings["min_wall_mm"]) < wall < hi <= TRAIN_T[1]:
        reject(field="task.field_spec.t_bounds")


def validate_adjoint_job(args):
    """Apply the same closed task to the optimization.study job arguments."""
    if not isinstance(args, dict):
        reject(field="args")
    task = dict(args)
    output = task.pop("output_dir", None)
    if not isinstance(output, str) or not output.strip():
        reject(field="args.output_dir")
    workers = task.pop("workers", None)
    if type(workers) is not int or workers != 1:
        reject(field="args.workers")
    if task.get("kind") != "adjoint" or "base" in task:
        reject(field="args")
    task["base"] = dict(revision=0, config=task.pop("config", None))
    validate(task, "Task", "args")
    _adjoint(task)


def research_acknowledgment_sha256(plan_sha256):
    """Bind consent to the sealed phase plan and its qualification evidence."""
    from .study_security import digest

    validate(plan_sha256, "H", "plan_sha256")
    return digest(["research_unqualified", "phase_v2", plan_sha256])


def validate_adjoint_export(task, preview):
    """Check an export against a verified, unexpired official preview."""
    validate(task, "Task", "task")
    if (task["kind"] != "export" or not isinstance(preview, dict)
            or preview.get("route") != "phase_v2" or preview.get("export_allowed") is not True):
        reject("handoff_disabled")
    if any(task[key] != preview.get(key) for key in ("preview_token", "plan_sha256")):
        reject("stale_source")
    states = preview.get("states")
    validate(states, "AdjointStates", "preview.states")
    if (states["recompute"] != "passed" or states["comparison"] != "improved"
            or states["physical"] != "passed" or states["qc"] not in ("pass", "warn")):
        reject("handoff_disabled")
    design = preview.get("design")
    if not isinstance(design, dict) or design.get("status") != states["design"]:
        reject("evidence_invalid")
    warning = preview.get("warning_sha256")
    if (states["qc"] == "warn" and not warning) or task.get("confirmed_warning_sha256") != warning:
        reject(field="task.confirmed_warning_sha256")
    if states["handoff"] == "research_only" and states["design"] == "rejected":
        reasons = design.get("reasons")
        if (design.get("eligible") is not False or not isinstance(reasons, list) or not reasons
                or not all(isinstance(s, str) and s.strip() for s in reasons)
                or preview.get("watermark") != "research_unqualified"):
            reject("evidence_invalid")
        if (task.get("research_handoff") is not True
                or task["research_acknowledgment_sha256"] != preview.get("research_acknowledgment_sha256")):
            reject("research_ack_required", "task.research_acknowledgment_sha256")
    elif (states["handoff"] != "ready" or states["design"] != "eligible"
          or design.get("eligible") is not True or "research_handoff" in task
          or preview.get("research_acknowledgment_sha256") is not None
          or preview.get("watermark") == "research_unqualified"):
        reject("handoff_disabled")


def _task(t):
    kind = t["kind"]
    if kind in ("ntop_check", "ntop_build"):
        if t["target"].get("t_shell_mm", 1) <= 0.2:
            reject(field="task.target.t_shell_mm")
        if kind == "ntop_build" and ("confirmed_transfer_sha256" in t) != (t["mode"] == "remote"):
            reject(field="task.confirmed_transfer_sha256")
    if "base" in t and t["base"]["revision"] >= 2**32:
        reject(field="task.base.revision")
    if kind == "adjoint":
        return _adjoint(t)
    for key in ("coarse_grid", "fine_grid"):
        if t.get(key) and (min(t[key]) < 2 or math.prod(t[key]) > 10_000_000):
            reject("capacity", "task." + key)
    if kind == "preview":
        sample = t["sample"]
        if sample.get("route") == "phase_v2":
            from tm1.applications.optimization.ntop_mapping import _validate_sample
            _validate_sample(sample)
        if math.prod(sample["counts"]) > LIMITS["max_export_points"]:
            reject("point_limit", "task.sample.counts")
        if sample["sampling"] == "boundaries" and min(sample["counts"][:2]) < 2:
            reject(field="task.sample.counts")
    if kind in ("quick", "parametric"):
        parent = t.get("parametric_space", t)
        from tm1.applications.design.verify_3d import normalize_port_template, validate_port_arrangement

        template = normalize_port_template(parent["port_template"])
        try:
            validate_port_arrangement(parent["arrangement"], template)
        except ValueError:
            reject(field="task.arrangement")
    if kind == "quick":
        if t["mode"] == "full_3d":
            template = t["template_config"]
            shapes = t["envelopes_m"]
            if (t.get("desktop_hx_v1") is not True or t["refine"] or template["solver"]["Nz"] < 2
                    or not template["flags"].get("desktop_hx_v1") or any(len(d) != 3 for d in shapes)
                    or len({tuple(d) for d in shapes}) != len(shapes)):
                reject(field="task.envelopes_m")
        rows = t["cases"]
        if len(rows) > 4 or len({r["case"] for r in rows}) != len(rows):
            reject(field="task.cases")
        for r in rows:
            if (
                (r["Q_W"] is None) == (r["dT_hot_K"] is None)
                or r["T_in_hot_K"] <= r["T_in_cold_K"]
                or max(r["dP_hot_limit_frac"], r["dP_cold_limit_frac"]) > 1
            ):
                reject(field="task.cases")
        if t["mode"] == "fixed" and t["refine"]:
            reject(field="task.refine")
        if math.prod(map(len, t.get("nodes", {}).values())) > 1024:
            reject("capacity", "task.nodes")
    if kind not in ("parametric", "continuous"):
        return
    s = t["search"]
    if (
        s["n_init"] + s["n_iter"] * s["q_batch"] > 1024
        or s["q_batch"] > 1024
        or s["seed"] >= 2**31
    ):
        reject("capacity", "task.search")
    ids = (
        [c["condition_id"] for c in t["conditions"]] if t["conditions"] else ["current"]
    )
    if (
        len(ids) > 4
        or len(set(ids)) != len(ids)
        or any(c["T_in_A_K"] <= c["T_in_B_K"] for c in t["conditions"] or [])
    ):
        reject(field="task.conditions")
    req = t.get("parametric_requirements") or t.get("mass_requirements")
    if req and set(req["conditions"]) != set(ids):
        reject(field="task.conditions")
    mode = t.get("objective_mode") or req["objective_mode"]
    if s["method"] not in (
        "sobol",
        "qlognehvi" if mode == "pareto_q_dp" else "qlognei",
    ):
        reject(field="task.search.method")
    cfg = t["base"]["config"]
    volume = cfg["solver"]["Nz"] >= 2
    if kind == "continuous":
        f = t["field_spec"]
        dims = [f["n_ctrl_x"], f["n_ctrl_y"], f.get("n_ctrl_z", 1)]
        if (
            (mode == "min_mass") != (req is not None)
            or ("n_ctrl_z" in f and not volume)
            or (not cfg.get("flags", {}).get("desktop_hx_v1") and volume != ("n_ctrl_z" in f))
            or f["spline_order"] > 3
        ):
            reject(field="task.field_spec")
        if f["symmetric_y"]:
            dims[1] = (dims[1] + 1) // 2
        if f["n_ctrl_y"] > 32 or max(dims) > 32 or 2 * math.prod(dims) > 1024:
            reject("capacity", "task.field_spec")
        if "smoothness" in t:
            from tm1.applications.optimization.field_smoothness import normalize_smoothness
            normalize_smoothness(t["smoothness"])
            if s["method"] != "sobol":
                from tm1.applications.optimization.multi_condition_optimizer import check_gradient_budget
                try:
                    check_gradient_budget(f, s["q_batch"])
                except ValueError:
                    reject("capacity", "task.field_spec")
    else:
        space = t["parametric_space"]
        variables = space["variables"]
        if (
            not volume
            or (not cfg.get("flags", {}).get("desktop_hx_v1") and cfg["geometry"].get("delta_levelset", 0) != 0)
            or (cfg.get("zones", {}).get("enabled") and set(variables) & {"L_cell_mm", "t_wall_mm"})
            or not 2 <= len(variables) <= 8
            or len(set(variables)) != len(variables)
            or len(variables) != len(space["bounds"])
        ):
            reject(field="task.parametric_space")
        sizes = {"L_dom_m", "H_dom_m", "Lz_m"}
        if (
            mode == "min_volume"
            and not sizes.intersection(variables)
            or mode == "min_mass"
            and not (sizes | {"L_cell_mm", "t_wall_mm"}).intersection(variables)
            or space["port_template"]["kind"] != "partial_template"
            and set(variables) & {"w_frac", "in_ctr_frac", "out_ctr_frac"}
        ):
            reject(field="task.parametric_space.variables")
        heat = ["Q_min_W" in c for c in req["conditions"].values()]
        if (
            any(heat) != all(heat)
            or mode != "pareto_q_dp"
            and not all(heat)
            or all(heat)
            and "Q_ref_W" in req
        ):
            reject(field="task.parametric_requirements")
