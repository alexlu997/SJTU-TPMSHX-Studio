"""Verify historical parameter packages and publish checked phase point maps."""

from dataclasses import dataclass
from copy import deepcopy
import hashlib
import tempfile
from datetime import datetime, timezone
import math
from pathlib import Path
import shutil

import numpy as np

from tm1.applications.worker.study_protocol import reject, validate
from tm1.applications.worker.study_security import digest, file_info, read, relative
from tm1.applications.worker.history_store import _sha256_file_raw
from tm1.applications.worker.job_store import compact
from tm1.file_io.result_io import load_result_header, open_result_fields
from tm1.physical_models.continuous_field import from_decision_vector
from tm1.physical_models.tpms_geometry import _C_from_tL
from tm1.postprocess.lattice_mesh import phase_rule_text
from tm1.preprocess.grid_preview import preview_grid_config, _FACE_BY_DIR, _ALIGN_TOL_M
from .export_ntop_csv import (
    MAX_EXPORT_POINTS,
    csv_blocks,
    sample_field,
    _write_scalar_field_csv,
    _write_geometry_csv,
)

NAMES = (
    "Lfield.csv",
    "tfield.csv",
    "geometry.csv",
    "controls.csv",
    "ports.csv",
    "ntop_mapping.json",
    "provenance.json",
)
GEOMETRY = "x_mm,y_mm,z_mm,L_mm,t_mm"
PORTS = (
    "side,role,face,flow_x,flow_y,flow_z,center_x_mm,center_y_mm,center_z_mm,"
    "x_min_mm,x_max_mm,y_min_mm,y_max_mm,z_min_mm,z_max_mm,full_face"
)
CHECKLIST = [
    "以 mm 建立右手坐标系，原点至外域最大角为包络，二维沿 +z 拉伸。",
    "分别用 Import Point Map 导入 Lfield.csv 和 tfield.csv，关闭标题行。前三列为位置 mm，第四列为长度 mm。核对点数、角点、范围及中心采样的边界延拓。",
    "核对拓扑、周期、物理壁厚、方向、相位和 controls.csv。变周期需记录分级相位和插值方案，检查最薄处与两流道连通性。",
    "按 ports.csv 建立矩形开孔，核对面、中心、切向范围、流向和整面标志。裁切加壳和布置集流腔后检查隔离、贯通、壁厚及泄漏，另行设计壳厚和法兰。",
    "保存 nTop 版本、导入参数、设计编号与来源摘要。另行验证实体几何与性能，导入成功不能证明可直接制造。",
]


@dataclass
class Plan:
    preview: dict
    mapping: dict
    provenance: dict
    fields: tuple
    controls: tuple
    phase: object = None
    implicit_grid: object = None
    card: bytes = b""


def domain(cfg, depth):
    g = cfg["geometry"]
    dim = 3 if cfg["solver"]["Nz"] > 1 else 2
    stored = g.get("Lz_m")
    if stored is not None and depth is not None:
        reject(field="task.sample.extrusion_depth_mm")
    if not stored and (dim == 3 or not depth):
        reject("depth_required")
    lengths = [
        g["L_dom_m"] * 1000,
        g["H_dom_m"] * 1000,
        stored * 1000 if stored else depth,
    ]
    if not all(math.isfinite(x) and x > 0 for x in lengths):
        reject("invalid", "geometry")
    return dim, lengths, "archive" if stored else "user_extrusion"


def ports(cfg, domain_mm):
    preview = preview_grid_config(cfg)
    result = []
    for p in preview["ports"]:
        op = p["physical_opening"]
        center = [x * 1000 for x in op["center_m"]]
        flow = p["flow_direction"]
        spans = {k: [x * 1000 for x in pair] for k, pair in op["ranges_m"].items()}
        if len(center) == 2:
            center.append(domain_mm[2] / 2)
            spans["z"] = [0.0, domain_mm[2]]
            flow = flow + [0]
        ranges = [spans.get(axis, [x, x]) for axis, x in zip("xyz", center)]
        result.append(
            dict(
                side=p["side"],
                role=p["role"],
                face=p["face"],
                flow=flow,
                center_mm=center,
                ranges_mm=ranges,
                full_face=p["full_face"],
            )
        )
    verify_ports(result, domain_mm)
    return result


def verify_ports(rows, domain_mm):
    tol = 1000 * _ALIGN_TOL_M
    if [(p["side"], p["role"]) for p in rows] != [
        (s, r) for s in "AB" for r in ("inlet", "outlet")
    ]:
        reject("invalid", "ports")
    for i, p in enumerate(rows):
        faces = next(
            (v for v in _FACE_BY_DIR.values() if list(v[2]) == p["flow"]), None
        )
        if (
            not faces
            or p["face"] != faces[i % 2]
            or rows[i // 2 * 2]["flow"] != p["flow"]
        ):
            reject("invalid", "ports")
        full = True
        for a, ((lo, hi), mid, span) in enumerate(
            zip(p["ranges_mm"], p["center_mm"], domain_mm, strict=True)
        ):
            if not (-tol <= lo <= hi <= span + tol and abs((lo + hi) / 2 - mid) <= tol):
                reject("invalid", "ports")
            if p["flow"][a]:
                if (
                    hi != lo
                    or abs(lo - (span if p["face"].endswith("max") else 0)) > tol
                ):
                    reject("invalid", "ports")
            else:
                if hi <= lo:
                    reject("invalid", "ports")
                full = full and abs(lo) <= tol and abs(hi - span) <= tol
        if full != p["full_face"]:
            reject("invalid", "ports")


def field(cfg):
    g = cfg["geometry"]
    xyz = cfg["solver"]["Nz"] > 1
    if cfg.get("zones", {}).get("enabled"):
        if cfg["zones"]["axis"] != "continuous":
            reject("unsupported")
        spec = dict(cfg["zones"]["config"])
        x = spec.pop("x_decision")
    else:
        x = [g["L_cell_mm"], g["t_wall_mm"]]
        spec = dict(
            n_ctrl_x=1,
            n_ctrl_y=1,
            symmetric_y=False,
            spline_order=1,
            L_bounds=[x[0]] * 2,
            t_bounds=[x[1]] * 2,
        )
        if xyz:
            spec["n_ctrl_z"] = 1
    dims = dict(Lz_domain=g["Lz_m"]) if spec.get("n_ctrl_z") is not None else {}
    return from_decision_vector(
        x, g["tpms"], g["k_s_W_mK"], g["L_dom_m"], g["H_dom_m"], **spec, **dims
    )


def limits(arr):
    return [float(arr.min()), float(arr.max())]


def load_summary(cfg):
    fc = field(cfg)
    s = cfg["solver"]
    _, lengths, _ = domain(cfg, None)
    return dict(
        shape=[s["N" + k] for k in "xyz"],
        domain_mm=lengths,
        topology=cfg["geometry"]["tpms"],
        ports=ports(cfg, lengths),
        L_range_mm=limits(fc.L_ctrl),
        t_range_mm=limits(fc.t_ctrl),
        warnings_zh=["仅载入构型，未自动启动计算。"],
    )


def verify_result(cfg, fc, artifact, *, verified_result_sha256=None):
    case_dir, run, case_id, result_id = artifact
    path = run / "results.h5"
    head = load_result_header(path, include_model_parameters=False)
    met = read(run / "metrics.json")
    if (
        head.case_id != case_id
        or head.result_id != result_id
        or met.get("source_result_id") != result_id
    ):
        reject("evidence_invalid")
    if case_dir:
        from tm1.file_io.case_io import load_case
        from tm1.data_types.portable_data import mutable_data

        saved = load_case(case_dir / "case.yaml")
        if saved.case_id != case_id or mutable_data(saved.config_snapshot) != cfg:
            reject("evidence_invalid")
    g = cfg["geometry"]
    axes = list("xyz" if cfg["solver"]["Nz"] > 1 else "xy")
    params = head.metadata["parameters"]
    delta = (
        params["delta_levelset"]
        if len(axes) == 3
        else params["run_settings"]["geometry"]["delta_levelset"]
    )
    if (
        head.grid["length_unit"] != "m"
        or list(head.grid["axis_order"]) != axes
        or params["tpms_type"] != g["tpms"]
        or delta != g["delta_levelset"]
    ):
        reject("evidence_invalid")
    centers = []
    for k, key in zip(axes, ("L_dom_m", "H_dom_m", "Lz_m")):
        widths = np.asarray(head.grid["d" + k])
        edges = np.asarray(head.grid[k + "_edges"])
        if (
            widths.ndim != 1
            or widths.size != cfg["solver"]["N"+k]
            or not np.isfinite(widths).all()
            or not (widths > 0).all()
            or not np.array_equal(edges, np.r_[0.0, np.cumsum(widths)])
            or not math.isclose(edges[-1], g[key], abs_tol=_ALIGN_TOL_M)
        ):
            reject("evidence_invalid")
        centers.append((edges[1:] + edges[:-1]) / 2)
    with open_result_fields(path) as reader:
        for name, expected in zip(
            ("L_field_m", "t_field_m"), fc.evaluate_box(*centers)
        ):
            sel = reader.load_design_field(name)
            if (
                sel.source_result_id != result_id
                or sel.unit != "m"
                or sel.association != "cell"
                or list(sel.axes) != axes
                or tuple(sel.shape) != expected.shape
                or not np.allclose(sel.values * 1000, expected, rtol=1e-10, atol=1e-12)
            ):
                reject("evidence_invalid")
    return dict(
        case_id=case_id,
        result_id=result_id,
        converged=bool(head.run_status["converged"]),
        integrity="result_verified",
        result_sha256=verified_result_sha256 or _sha256_file_raw(path),
        metrics_sha256=_sha256_file_raw(run / "metrics.json"),
    )


def tpms(cfg, fc):
    g = cfg["geometry"]
    topo = g["tpms"]
    delta = g["delta_levelset"]
    varied = bool(np.ptp(fc.L_ctrl))
    variable = varied or bool(np.ptp(fc.t_ctrl))
    co2 = any(cfg["fluid_" + s]["type"] == "co2" for s in "AB")
    threshold = (
        None
        if variable or co2
        else float(_C_from_tL(topo, float(fc.t_ctrl.flat[0] / fc.L_ctrl.flat[0])))
    )
    equation = {
        "Diamond": "φ=sX·sY·sZ+sX·cY·cZ+cX·sY·cZ+cX·cY·sZ",
        "Gyroid": "φ=sX·cY+sY·cZ+sZ·cX",
    }[topo]
    return dict(
        topology=topo,
        implicit_equation=equation,
        phase_variables="X,Y,Z 由操作者定义" if varied else "(X,Y,Z)=2π(x,y,z)/L",
        phase_rule="operator_required" if varied else "uniform_periodic",
        delta_levelset=delta,
        wall_convention_zh="t 为物理壁厚，C 为无量纲阈值。不同模型的几何等价性须独立验证。",
        phase_A=phase_rule_text("A", delta),
        phase_B=phase_rule_text("B", delta),
        phase_solid=phase_rule_text("S", delta),
        threshold_model="co2" if co2 else "tm1.tpms_geometry",
        threshold_value=threshold,
        geometry_model="co2" if co2 else "tpms",
        k_s_W_mK=g["k_s_W_mK"],
    )


def plan(cfg, task, accepted, source, artifact, batch, *, verified_result_sha256=None, cancel=None, workers=1):
    sample = task["sample"]
    v2 = sample.get("route") == "phase_v2"
    if v2:
        _validate_sample(sample)
        if source is None and artifact is None:
            reject("evidence_invalid")
    else:
        validate(sample, "Sample", "task.sample")
    counts = sample["counts"]
    n = math.prod(counts)
    if n > MAX_EXPORT_POINTS:
        reject("point_limit")
    dim, domain_mm, depth = domain(cfg, sample.get("extrusion_depth_mm"))
    if (not v2 and dim == 2 and counts[2] != 1) or (
        sample["sampling"] == "boundaries" and min(counts[:dim]) < 2
    ):
        reject("invalid", "task.sample.counts")
    fc = field(cfg)
    warnings = []
    stamp = dict(
        source=task["source"],
        config_sha256=digest(cfg),
        result_sha256=None,
        metrics_sha256=None,
        case_id=None,
        result_id=None,
        integrity="screening_verified",
        converged=None,
        check=None,
        track=None,
        warnings_zh=warnings,
    )
    if artifact:
        stamp.update(verify_result(cfg, fc, artifact, verified_result_sha256=verified_result_sha256))
        if not stamp["converged"]:
            warnings.append("求解未收敛，仅导出几何。")
    else:
        warnings.append("筛选构型，未做三维复核。开孔由选定模板生成。")
    original = accepted["original"]
    hashes = dict(
        parent_sha256=None,
        frozen_sha256=None,
        case_yaml_sha256=None,
        case_payload_sha256=None,
        batch_sha256=None,
        fine_record_sha256=None,
    )
    if source is None:
        fmt = "run"
        stamp["source_sha256"] = stamp["result_sha256"]
        if v2 and accepted["archive"].get("metrics_sha256") not in (None, stamp["metrics_sha256"]):
            reject("evidence_invalid")
        if v2 and accepted["archive"].get("result_sha256") not in (None, stamp["result_sha256"]):
            reject("evidence_invalid")
        if not accepted["archive"]["metrics_sha256"]:
            warnings.append("仅本次核算指标摘要。")
    else:
        from tm1.applications.design.record import FILE_NAME

        quick = original["kind"] == "quick"
        path = source / (FILE_NAME if quick else "optimization.json")
        doc = read(path, 256 * 1024**2)
        fmt = doc["format"]
        stamp["source_sha256"] = _sha256_file_raw(path)
        pick = task["source"]["pick"]
        idx = pick["key"]["index"]
        rows = doc["rows" if quick else "history"]
        if (type(idx) is not int or not 0 <= idx < len(rows)
                or digest(rows[idx]) != pick["key"]["row_sha256"]):
            reject("stale_source")
        saved = read(source.parent / "view.json", 128 * 1024**2)
        stamp.update(
            track=saved["track"], check=saved["details"][idx]["row"]["mark"]["check"]
        )
        if stamp["check"] == "flipped":
            warnings.append("复核未通过。")
        elif not quick and pick["grid"] == "coarse":
            warnings.append("粗网格构型，不代表精细复核通过。")
        parent = read(source.parent / "accepted.json")["parent"]
        if parent:
            hashes["parent_sha256"] = parent["evidence_sha256"]
        if batch:
            hashes.update(
                batch_sha256=_sha256_file_raw(batch),
                frozen_sha256=_sha256_file_raw(source / "optimization-input.json"),
            )
            if original["kind"] == "parametric":
                record = (doc.get("fine_checks", {}).get(str(idx)) or {}).get(
                    "record_file"
                )
                if record:
                    hashes["fine_record_sha256"] = _sha256_file_raw(
                        source / relative(record)
                    )
            elif pick["grid"] == "fine":
                hashes["fine_record_sha256"] = _sha256_file_raw(
                    batch.parent.parent / "check.json"
                )
    if artifact and artifact[0]:
        hashes.update(
            case_yaml_sha256=_sha256_file_raw(artifact[0] / "case.yaml"),
            case_payload_sha256=_sha256_file_raw(artifact[0] / "case.h5"),
        )
    if v2:
        return _phase_plan(cfg, fc, dim, domain_mm, depth, sample, stamp, fmt, accepted, hashes,
                           None if source is None else doc, cancel, workers)
    lengths = (fc.L_domain, fc.H_domain) + ((cfg["geometry"]["Lz_m"],) if dim == 3 else ())
    coord, L, t = sample_field(fc, counts[:dim], lengths, sample["sampling"])
    ctrl = _controls(fc)[0]
    if dim == 2:
        coord = (*coord, np.array([0.0]))
        L, t = L[:, :, None], t[:, :, None]
        warnings.append("二维场沿 +z 拉伸，性能仍按原二维求解口径解释。")
    for lval, tval in ((L, t), (fc.L_ctrl, fc.t_ctrl)):
        if not (
            np.isfinite(lval).all()
            and np.isfinite(tval).all()
            and (lval > 2 * tval).all()
            and (tval > 0).all()
        ):
            reject("invalid", "fields")
    model = tpms(cfg, fc)
    if model["phase_rule"] == "operator_required":
        warnings.append("变周期相位需要操作者定义，不能直接用位置除以局部周期。")
    openings = ports(cfg, domain_mm)
    ranges = [limits(x) for x in coord]
    common = dict(
        dimension=dim,
        domain_mm=domain_mm,
        origin_mm=[0, 0, 0],
        depth_source=depth,
        point_count=n,
        control_count=int(fc.L_ctrl.size),
        port_count=4,
        ports=openings,
    )
    config = dict(
        topology=fc.tpms_type,
        field_spec=original.get("field_spec"),
        sample=sample,
        port_template=original.get("port_template")
        or original.get("parametric_space", {}).get("port_template"),
    )
    proof = dict(
        format="tm1.ntop-provenance/1",
        mapping=NAMES[5],
        source=stamp,
        source_format=fmt,
        configuration=config,
        software=accepted["software"],
        warnings_zh=warnings,
        **hashes,
    )

    def stats(v):
        return dict(
            min_mm=float(v.min()), max_mm=float(v.max()), mean_mm=float(v.mean())
        )

    mapping = dict(
        common,
        format="tm1.ntop-reverse-mapping/1",
        coordinate_units="mm",
        field_units="mm",
        axis_order=list("xyz"),
        handedness="right",
        counts=counts,
        sampling=sample["sampling"],
        row_order="x fastest, then y, then z",
        control_counts=[len(x) for x in ctrl],
        coordinate_ranges_mm=ranges,
        fields=dict(L=stats(L), t=stats(t)),
        tpms=model,
        source=stamp,
        checklist_zh=CHECKLIST,
    )
    sha = digest([mapping, proof])
    mapping["plan_sha256"] = proof["plan_sha256"] = sha
    preview = dict(
        common,
        plan_sha256=sha,
        stamp=stamp,
        sample=sample,
        topology=fc.tpms_type,
        ranges_mm=ranges,
        estimated_bytes=estimate(coord, L, t)
        + len(compact([proof, mapping]).encode())
        + fc.L_ctrl.size * 90
        + 2500,
        envelope_volume_mm3=math.prod(domain_mm),
        L_range_mm=limits(L),
        t_range_mm=limits(t),
        checks=dict(
            source=True, domain=True, coordinates=True, fields=True, ports=True
        ),
        warnings_zh=warnings,
    )
    return Plan(preview, mapping, proof, (coord, L, t), (ctrl, fc.L_ctrl, fc.t_ctrl))


def estimate(axes, L, t):
    n = L.size
    coords = sum(
        sum(len("%.17g" % v) + 1 for v in axis) * (n // len(axis)) for axis in axes
    )
    fields = sum(
        sum(len("%.17g" % v) + 1 for v in a.ravel()[:: max(1, n // 512)])
        * max(1, n // 512)
        for a in (L, t)
    )
    return 3 * coords + 2 * fields


def port_lines(ports):
    for p in ports:
        values = [
            *p["flow"],
            *p["center_mm"],
            *(x for pair in p["ranges_mm"] for x in pair),
            int(p["full_face"]),
        ]
        yield ",".join(
            [p["side"], p["role"], p["face"], *("%.17g" % x for x in values)]
        )


def check_table(path, data, indices, header=None):
    axes, L, t = data
    a, b, c = axes
    with path.open(encoding="utf-8") as stream:
        if header and stream.readline() != header + "\n":
            reject("evidence_invalid")
        for i, (lval, tval) in enumerate(
            zip(L.ravel(order="F"), t.ravel(order="F"), strict=True)
        ):
            point = (
                a[i % len(a)],
                b[(i // len(a)) % len(b)],
                c[i // (len(a) * len(b))],
                lval,
                tval,
            )
            line = stream.readline()
            if not line.endswith("\n") or line[:-1] != ",".join(
                "%.17g" % point[j] for j in indices
            ):
                reject("evidence_invalid")
        if stream.read(1):
            reject("evidence_invalid")


def verify_package(plan, folder, *, expected_files=None):
    folder = Path(folder)
    if plan.phase is not None:
        return _verify_v2(plan, folder, expected_files=expected_files)
    if (folder.is_symlink() or folder.is_junction() or not folder.is_dir()
            or sorted(p.name for p in folder.iterdir()) != sorted(NAMES)):
        reject("evidence_invalid")
    for name in NAMES:
        p = folder / name
        if not p.is_file() or p.is_symlink() or p.stat().st_nlink != 1:
            reject("path_denied")
    check_table(folder / NAMES[0], plan.fields, (0, 1, 2, 3))
    check_table(folder / NAMES[1], plan.fields, (0, 1, 2, 4))
    check_table(folder / NAMES[2], plan.fields, range(5), GEOMETRY)
    check_table(folder / NAMES[3], plan.controls, range(5), GEOMETRY)
    verify_ports(plan.preview["ports"], plan.preview["domain_mm"])
    with (folder / NAMES[4]).open(encoding="utf-8") as stream:
        for line in (PORTS, *port_lines(plan.preview["ports"])):
            if stream.readline() != line + "\n":
                reject("evidence_invalid")
        if stream.read(1):
            reject("evidence_invalid")
    files = [file_info(folder / name) for name in NAMES]
    for i, doc in ((5, plan.mapping), (6, plan.provenance)):
        if compact(read(folder / NAMES[i])) != compact(dict(doc, files=files[:i])):
            reject("evidence_invalid")
    if expected_files is not None and expected_files != files:
        reject("evidence_invalid")
    return files


def write_package(plan, folder, *, confirmed_warning_sha256=None, cancel=None):
    folder = Path(folder)
    if plan.phase is not None:
        return _write_v2(plan, folder, confirmed_warning_sha256, cancel)
    if shutil.disk_usage(folder.parent).free < plan.preview["estimated_bytes"]:
        reject("disk_full")
    folder.mkdir()
    axes, L, t = plan.fields
    _write_scalar_field_csv(folder / NAMES[0], axes, L)
    _write_scalar_field_csv(folder / NAMES[1], axes, t)
    _write_geometry_csv(folder / NAMES[2], axes, L, t)
    _write_geometry_csv(folder / NAMES[3], *plan.controls)
    with (folder / NAMES[4]).open("x", encoding="utf-8", newline="\n") as stream:
        for line in (PORTS, *port_lines(plan.preview["ports"])):
            stream.write(line + "\n")
    plan.provenance["created_utc"] = (
        datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    for i, doc in ((5, plan.mapping), (6, plan.provenance)):
        files = [file_info(folder / name) for name in NAMES[:i]]
        (folder / NAMES[i]).write_text(
            compact(dict(doc, files=files)) + "\n", encoding="utf-8"
        )
    return dict(
        plan_sha256=plan.preview["plan_sha256"], files=verify_package(plan, folder)
    )


V2_NAMES = (
    *NAMES[:5],
    *(f"phase_{a}.csv" for a in "xyz"),
    *(f"grad_phase_{a}.csv" for a in "xyz"),
    "ntop_formula_zh.md",
    *NAMES[-2:],
)
V2_IMPLICIT_NAMES = (*V2_NAMES[:-2], "tpms_implicit.csv", *V2_NAMES[-2:])
PACKAGE_LIMIT = 512 << 20


def _validate_sample(sample):
    optional = {"extrusion_depth_mm", "implicit_counts", "min_wall_mm"}
    if set(sample) - optional != {"counts", "sampling", "route"} or sample["sampling"] != "boundaries":
        reject("invalid", "task.sample")
    for name in ("counts", "implicit_counts"):
        if name == "implicit_counts" and sample.get(name) is None:
            continue
        shape = sample[name]
        if (
            type(shape) is not list
            or len(shape) != 3
            or any(type(v) is not int or v < 2 or v >= 2**53 for v in shape)
        ):
            reject("invalid", "task.sample." + name)
    for name in ("extrusion_depth_mm", "min_wall_mm"):
        x = sample.get(name)
        if x is not None and (type(x) not in (int, float) or not math.isfinite(x) or x <= 0):
            reject("invalid", "task.sample." + name)


def _controls(fc):
    z = np.array([0.0]) if fc.ctrl_z is None else fc.ctrl_z * 1000
    return (fc.ctrl_x * 1000, fc.ctrl_y * 1000, z), fc.L_ctrl.copy(), fc.t_ctrl.copy()


def _smoothness(original, report, cfg):
    from .field_smoothness import POLICY, normalize_smoothness, validate_decision

    if ("smoothness" in original) != ("smoothness" in (report or {})):
        reject("evidence_invalid")
    if "smoothness" not in original:
        if "proposal_policy" in (report or {}):
            reject("evidence_invalid")
        return {}
    if (
        original["kind"] != "continuous"
        or report["smoothness"] != original["smoothness"]
        or report.get("proposal_policy") != POLICY
    ):
        reject("evidence_invalid")
    spec = dict(cfg["zones"]["config"])
    x = spec.pop("x_decision")
    g = cfg["geometry"]
    limits = normalize_smoothness(original["smoothness"])
    domain_m = [g["L_dom_m"], g["H_dom_m"]]
    if spec.get("n_ctrl_z") is not None:
        domain_m.append(g["Lz_m"])
    return dict(
        smoothness=limits,
        proposal_policy=POLICY,
        smoothness_check=validate_decision(x, spec, domain_m, limits),
    )


def _phase_plan(cfg, fc, dim, D, depth, sample, stamp, fmt, accepted, hashes, report, cancel, workers):
    from tm1.physical_models.tpms_phase import from_control_field, check_refinement, RULE, PHASE_RULE
    from tm1.postprocess.lattice_qc import quality_check, prepare_implicit
    from .ntop_formula import parameters, render, VERSION

    original = accepted["original"]
    constraint = _smoothness(original, report, cfg)
    warnings = stamp["warnings_zh"]
    if dim == 2:
        warnings.append("二维来源按指定深度沿 z 拉伸，热工性能仍为二维结果。")
    model = tpms(cfg, fc)
    co2 = model["geometry_model"] == "co2"
    if co2:
        warnings.append("CO₂ 校准模型未提供可复用的阈值，实体等价性待核对。")
    model.update(
        phase_variables="未取模的三轴相位，单位 rad",
        phase_rule=PHASE_RULE,
        phase_A="d < -T/2",
        phase_B="d > T/2",
        phase_solid="|d| ≤ T/2",
    )
    openings = ports(cfg, D)
    phase = from_control_field(
        fc,
        sample["counts"],
        depth_mm=D[2] if fc.ctrl_z is None else None,
        delta=model["delta_levelset"],
        workers=workers,
        cancel=cancel,
    )
    comparison = check_refinement(phase, fc, cancel=cancel)
    qc = quality_check(
        phase,
        ports=openings,
        min_wall_mm=sample.get("min_wall_mm"),
        cancel=cancel,
        refinement=comparison,
        calibrated=not co2,
    )
    for code in qc["warnings"]:
        if code.endswith("_cut_fragments"):
            side = code[0]
            graph = qc["continuous_topology"]
            if graph["certified"]:
                count = graph["components_continuous"][side] - 1
                if count:
                    warnings.append(f"{side} 相有 {count} 个独立裁切分量，需检查实际裁切面并连接壳体。")
            else:
                warnings.append(f"{side} 相有边角残片，连续归属尚未确认。")
        elif code == "fragment_rejoined_main":
            warnings.append("部分体素残片在理想法向实体内与主相重新连通，重建后仍需核实通路。")
        elif code.startswith("port_exposed"):
            warnings.append(f"开口 {int(code.split('_')[-1]) + 1} 暴露对侧流道，需选择性封堵。")
        elif code == "screening":
            warnings.append("超出全域体素预算，仅供筛查，不能导出。")
        else:
            warnings.append(f"几何检查 {code} 需复核最差点并加密。")
    implicit, grid = prepare_implicit(
        phase,
        qc,
        sample.get("implicit_counts"),
        openings,
        min_wall_mm=sample.get("min_wall_mm"),
        cancel=cancel,
    )
    allowed = _certified(qc) and (not implicit["requested"] or implicit["eligible"])
    formula = parameters(phase, qc, implicit)
    controls = _controls(fc)
    for a in (*controls[0], *controls[1:]):
        a.flags.writeable = False
    names = V2_IMPLICIT_NAMES if grid is not None else V2_NAMES
    units = {name: "mm" for name in names[:4]}
    units.update({name: "rad" for name in names[5:8]})
    units.update({name: "rad/mm" for name in names[8:11]})
    units["ports.csv"] = "mm"
    if grid is not None:
        units["tpms_implicit.csv"] = "mm"
    common = dict(
        dimension=dim,
        source_dimension=dim,
        control_dimension=fc.L_ctrl.ndim,
        geometry_dimension=3,
        domain_mm=D,
        origin_mm=[0, 0, 0],
        depth_source=depth,
        point_count=phase.L.size,
        control_count=fc.L_ctrl.size,
        port_count=4,
        ports=openings,
    )

    def stats(v):
        return dict(min_mm=float(v.min()), max_mm=float(v.max()), mean_mm=float(v.mean()))

    mapping = dict(
        common,
        format="tm1.ntop-reverse-mapping/2",
        source=stamp,
        coordinate_units="mm",
        axis_order=list("xyz"),
        handedness="right",
        counts=list(phase.L.shape),
        sampling="boundaries",
        row_order="x fastest, then y, then z",
        control_counts=list(map(len, controls[0])),
        control_extension_z=fc.ctrl_z is None,
        coordinate_ranges_mm=[limits(a) for a in phase.axes],
        fields=dict(L=stats(phase.L), t=stats(phase.t)),
        field_units_by_file=units,
        tpms=model,
        phase=dict(
            version=2,
            algorithm=PHASE_RULE,
            anchor_rad=[0, 0, 0],
            axes=list("xyz"),
            phase_units="rad",
            gradient_units="rad/mm",
            jacobian_rows=list("xyz"),
            k0=phase.k0,
            integral_axes=list(phase.integral_axes),
            zero_modes=list(phase.zero_modes),
            discrete_residual=list(phase.residuals),
            gradient_residual=phase.gradient_residual,
            unwrapped=True,
            interpolation="tensor_hermite_zero_mixed",
            scalar_interpolation="trilinear",
            phase_plan_sha256=phase.phase_plan_sha256,
            refinement=comparison,
        ),
        wall=dict(
            wall_rule=RULE,
            reference_rule="tm1_threshold_v1",
            delta=phase.delta,
            threshold_model=model["threshold_model"],
            C=model["threshold_value"],
            K=phase.iterations,
            epsG=phase.eps_g,
            R_mm=phase.radius,
            Gmax=phase.g_max,
            truncated_distance=True,
            residual_limit_mm=1e-4 * phase.t_min,
            tangent_limit_mm=1e-3 * phase.t_min,
        ),
        qc=qc,
        implicit=implicit,
        formula=formula,
        ordered_names=list(names),
        csv_format="utf8_lf_17g_positive_zero_v2",
        warnings_zh=warnings,
    )
    proof = dict(
        format="tm1.ntop-provenance/2",
        mapping=names[-2],
        source=stamp,
        source_format=fmt,
        configuration=dict(
            topology=fc.tpms_type,
            field_spec=original.get("field_spec"),
            sample=sample,
            port_template=original.get("port_template")
            or original.get("parametric_space", {}).get("port_template"),
        ),
        software=accepted["software"],
        warnings_zh=warnings,
        formula_version=VERSION,
        phase_plan_sha256=phase.phase_plan_sha256,
        **hashes,
        **constraint,
    )
    preview = dict(
        common,
        stamp=stamp,
        sample=sample,
        topology=fc.tpms_type,
        ranges_mm=mapping["coordinate_ranges_mm"],
        envelope_volume_mm3=math.prod(D),
        L_range_mm=limits(phase.L),
        t_range_mm=limits(phase.t),
        checks=dict(source=True, domain=True, coordinates=True, fields=True, ports=True, geometry=allowed),
        warnings_zh=warnings,
        qc=qc,
        implicit=implicit,
        export_allowed=allowed,
        phase_plan_sha256=phase.phase_plan_sha256,
        ordered_names=list(names),
    )
    if not allowed:
        preview["preview_token"] = None
        issues = qc["failures"] + qc["unresolved"]
        if not qc["continuous_topology"]["certified"] and not issues:
            issues = ["continuous_topology_unresolved"]
        preview["reason_zh"] = (
            "；".join(implicit["reasons_zh"])
            if qc["export_allowed"]
            else "芯体检查未通过。" + "、".join(
                "未能证明整盒及六个裁切面的连续拓扑" if v == "continuous_topology_unresolved" else v
                for v in issues
            )
        )
    obj = Plan(
        deepcopy(preview),
        deepcopy(mapping),
        deepcopy(proof),
        (phase.axes, phase.L, phase.t),
        controls,
        phase,
        grid,
        render(formula),
    )
    _seal(obj, cancel)
    return obj


def _certified(qc):
    graph = qc.get("continuous_topology", {})
    return (
        qc.get("export_allowed") is True
        and qc["coverage"] == "full_voxel"
        and not qc["failures"]
        and not qc["unresolved"]
        and qc["wall"]["certified"] is True
        and graph.get("certified") is True
        and graph.get("scope") == "full_box_continuous_v1"
        and graph["unresolved_boxes"] == 0
        and len(graph["openings"]) == len(qc["ports"]) == 4
        and all(
            witness["port_index"] == i and witness["side"] == qc["ports"][i]["side"]
            for i, witness in enumerate(graph["openings"])
        )
    )


def _members(plan):
    return V2_IMPLICIT_NAMES if plan.implicit_grid is not None else V2_NAMES


def _blocks(plan, name):
    phase = plan.phase
    if name == "ntop_formula_zh.md":
        yield plan.card
    elif name == "ports.csv":
        for row in (PORTS, *port_lines(plan.mapping["ports"])):
            cols = row.split(",")
            yield (",".join("0" if x == "-0" else x for x in cols) + "\n").encode("utf-8")
    elif name == "tpms_implicit.csv":
        grid = plan.implicit_grid
        yield from csv_blocks(grid.axes, (grid.values,))
    elif name == "controls.csv":
        yield from csv_blocks(plan.controls[0], plan.controls[1:], GEOMETRY)
    elif name == "geometry.csv":
        yield from csv_blocks(phase.axes, (phase.L, phase.t), GEOMETRY)
    elif name in V2_NAMES[:2]:
        yield from csv_blocks(phase.axes, (phase.L if name == "Lfield.csv" else phase.t,))
    elif name in V2_NAMES[5:8]:
        yield from csv_blocks(phase.axes, (phase.P[..., V2_NAMES.index(name) - 5],))
    elif name in V2_NAMES[8:11]:
        i = V2_NAMES.index(name) - 8
        yield from csv_blocks(phase.axes, tuple(phase.J[..., i, j] for j in range(3)))
    else:
        reject("evidence_invalid")


def _json_bytes(doc):
    return (compact(doc) + "\n").encode("utf-8")


def _check_cancel(cancel):
    if cancel is not None and cancel.cancelled():
        raise RuntimeError("nTop export cancelled")


def _record(name, blocks, cancel=None):
    sha = hashlib.sha256()
    n = 0
    for block in blocks:
        _check_cancel(cancel)
        sha.update(block)
        n += len(block)
    return dict(name=name, bytes=n, sha256=sha.hexdigest())


def _documents(plan, records, created):
    mapping = _json_bytes(dict(plan.mapping, files=records))
    info = _record(NAMES[-2], (mapping,))
    proof = _json_bytes(dict(plan.provenance, created_utc=created, files=[*records, info]))
    return mapping, proof


def _seal(obj, cancel):
    records = []
    if obj.preview["export_allowed"]:
        for name in _members(obj)[:-2]:
            records.append(_record(name, _blocks(obj, name), cancel))
    if obj.implicit_grid is not None:
        implicit_record = next(r for r in records if r["name"] == "tpms_implicit.csv")
        for target in (obj.preview, obj.mapping):
            target["implicit"]["estimated_bytes"] = implicit_record["bytes"]
    obj.mapping["content_sha256"] = digest(records)
    sha = digest([obj.mapping, obj.provenance])
    obj.preview["plan_sha256"] = obj.mapping["plan_sha256"] = obj.provenance["plan_sha256"] = sha
    obj.preview["warning_sha256"] = (
        digest([sha, obj.mapping["warnings_zh"]]) if obj.mapping["warnings_zh"] else None
    )
    size = sum(r["bytes"] for r in records) + sum(
        map(len, _documents(obj, records, "2000-01-01T00:00:00.000000Z"))
    )
    obj.preview["estimated_bytes"] = size
    if size > PACKAGE_LIMIT:
        obj.preview["checks"]["geometry"] = False
        obj.preview.update(export_allowed=False, preview_token=None, reason_zh="包的总字节数超过 512 MiB。")
        if obj.preview["implicit"]["requested"]:
            obj.preview["implicit"]["eligible"] = False
            obj.preview["implicit"]["reasons_zh"].append(obj.preview["reason_zh"])


def _validate_seal(obj):
    m, p = dict(obj.mapping), dict(obj.provenance)
    if (
        obj.preview["sample"] != p["configuration"]["sample"]
        or obj.preview["warnings_zh"] != m["warnings_zh"]
        or obj.preview["ordered_names"] != m["ordered_names"]
        or obj.preview["qc"] != m["qc"]
        or obj.preview["stamp"] != m["source"]
        or obj.preview["implicit"] != m["implicit"]
    ):
        reject("stale_source")
    sha = m.pop("plan_sha256")
    if (
        sha != p.pop("plan_sha256")
        or sha != digest([m, p])
        or sha != obj.preview["plan_sha256"]
        or list(_members(obj)) != m["ordered_names"]
        or m["phase"]["phase_plan_sha256"] != obj.phase.phase_plan_sha256
        or not _certified(m["qc"])
        or m["implicit"]["requested"] != (obj.implicit_grid is not None)
        or (obj.implicit_grid is not None and not m["implicit"]["eligible"])
        or not obj.preview["export_allowed"]
        or obj.preview["estimated_bytes"] > PACKAGE_LIMIT
    ):
        reject("evidence_invalid")
    verify_ports(m["ports"], m["domain_mm"])


def _verify_v2(obj, folder, *, expected_files=None, expected_created=None, cancel=None):
    _validate_seal(obj)
    names = _members(obj)
    if (
        folder.is_symlink()
        or folder.is_junction()
        or not folder.is_dir()
        or sorted(p.name for p in folder.iterdir()) != sorted(names)
    ):
        reject("evidence_invalid")
    total = 0
    for name in names:
        path = folder / name
        if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
            reject("path_denied")
        total += path.stat().st_size
    if total > PACKAGE_LIMIT or total != obj.preview["estimated_bytes"]:
        reject("evidence_invalid")
    files = []
    for name in names[:-2]:
        with (folder / name).open("rb") as stream:
            for expected in _blocks(obj, name):
                _check_cancel(cancel)
                if stream.read(len(expected)) != expected:
                    reject("evidence_invalid")
            if stream.read(1):
                reject("evidence_invalid")
        files.append(file_info(folder / name))
    if digest(files) != obj.mapping["content_sha256"]:
        reject("evidence_invalid")
    try:
        created = read(folder / names[-1])["created_utc"]
        if (
            not isinstance(created, str)
            or not created.endswith("Z")
            or (expected_created is not None and created != expected_created)
            or datetime.fromisoformat(created).isoformat(timespec="microseconds").replace("+00:00", "Z")
            != created
        ):
            reject("evidence_invalid")
    except (ValueError, KeyError, TypeError):
        reject("evidence_invalid")
    for name, expected in zip(names[-2:], _documents(obj, files, created)):
        if (folder / name).read_bytes() != expected:
            reject("evidence_invalid")
        files.append(file_info(folder / name))
    if expected_files is not None and files != expected_files:
        reject("evidence_invalid")
    return files


def _write_v2(obj, folder, confirmation, cancel):
    _validate_seal(obj)
    warnings = obj.mapping["warnings_zh"]
    expected = digest([obj.mapping["plan_sha256"], warnings]) if warnings else None
    if confirmation != expected or obj.preview["warning_sha256"] != expected:
        reject("invalid", "confirmed_warning_sha256")
    if folder.exists() or folder.is_symlink():
        reject("path_denied")
    if shutil.disk_usage(folder.parent).free < obj.preview["estimated_bytes"]:
        reject("disk_full")
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".ntop-") as tmp:
        stage = Path(tmp) / "package"
        stage.mkdir()
        records = []
        names = _members(obj)
        for name in names[:-2]:
            with (stage / name).open("xb") as out:
                for block in _blocks(obj, name):
                    _check_cancel(cancel)
                    out.write(block)
            records.append(file_info(stage / name))
        created = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        for name, content in zip(names[-2:], _documents(obj, records, created)):
            (stage / name).write_bytes(content)
        files = _verify_v2(obj, stage, expected_created=created, cancel=cancel)
        _check_cancel(cancel)
        stage.rename(folder)
    return dict(plan_sha256=obj.preview["plan_sha256"], files=files)
