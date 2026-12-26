"""Create and verify the seven desktop nTop mapping files."""

from dataclasses import dataclass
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
    dims = dict(Lz_domain=g["Lz_m"]) if xyz else {}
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
            or not (widths > 0).all()
            or not np.array_equal(edges, np.r_[0.0, np.cumsum(widths)])
            or not math.isclose(edges[-1], g[key], abs_tol=_ALIGN_TOL_M)
        ):
            reject("evidence_invalid")
        centers.append((edges[1:] + edges[:-1]) / 2)
    with open_result_fields(path) as reader:
        for name, expected in zip(
            ("L_field_m", "t_field_m"), fc.evaluate_axes(*centers)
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


def plan(cfg, task, accepted, source, artifact, batch, *, verified_result_sha256=None):
    sample = task["sample"]
    validate(sample, "Sample", "task.sample")
    counts = sample["counts"]
    n = math.prod(counts)
    if n > MAX_EXPORT_POINTS:
        reject("point_limit")
    dim, domain_mm, depth = domain(cfg, sample["extrusion_depth_mm"])
    if (dim == 2 and counts[2] != 1) or (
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
        if (
            digest(doc["rows" if quick else "history"][idx])
            != pick["key"]["row_sha256"]
        ):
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
    lengths = (fc.L_domain, fc.H_domain) + ((fc.Lz_domain,) if dim == 3 else ())
    coord, L, t = sample_field(fc, counts[:dim], lengths, sample["sampling"])
    ctrl = tuple(x * 1000 for x in (fc.ctrl_x, fc.ctrl_y, fc.ctrl_z)[:dim])
    if dim == 2:
        ctrl = (*ctrl, np.array([0.0]))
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


def verify_package(plan, folder):
    if sorted(p.name for p in folder.iterdir()) != sorted(NAMES):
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
    return files


def write_package(plan, folder):
    folder = Path(folder)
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
