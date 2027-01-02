"""Bind desktop Study and run archives to checked nTop export plans."""

from datetime import datetime, timezone
from functools import wraps
import math
from pathlib import Path
import shutil

import numpy as np

from tm1.applications.worker.study_protocol import reject, validate
from tm1.applications.worker.study_security import digest, file_info, read, relative
from tm1.applications.worker.history_store import _sha256_file_raw
from tm1.applications.worker.job_store import compact

from . import phase_bundle as phase
from .export_ntop_csv import MAX_EXPORT_POINTS, sample_field, _write_scalar_field_csv, _write_geometry_csv
from .phase_bundle import (
    NAMES,
    GEOMETRY,
    PORTS,
    V2_NAMES as V2_NAMES,
    V2_IMPLICIT_NAMES as V2_IMPLICIT_NAMES,
    Plan,
    _controls,
    _documents as _documents,
    _members as _members,
    limits,
    port_lines,
    tpms,
)

CHECKLIST = [
    "以 mm 建立右手坐标系，原点至外域最大角为包络，二维沿 +z 拉伸。",
    "分别用 Import Point Map 导入 Lfield.csv 和 tfield.csv，关闭标题行。前三列为位置 mm，第四列为长度 mm。核对点数、角点、范围及中心采样的边界延拓。",
    "核对拓扑、周期、物理壁厚、方向、相位和 controls.csv。变周期需记录分级相位和插值方案，检查最薄处与两流道连通性。",
    "按 ports.csv 建立矩形开孔，核对面、中心、切向范围、流向和整面标志。裁切加壳和布置集流腔后检查隔离、贯通、壁厚及泄漏，另行设计壳厚和法兰。",
    "保存 nTop 版本、导入参数、设计编号与来源摘要。另行验证实体几何与性能，导入成功不能证明可直接制造。",
]


def _as_study(function):
    """Translate core rejections at the desktop protocol boundary."""
    @wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except phase.BundleError as error:
            reject(error.code, error.field)

    return call


domain = _as_study(phase.domain)
field = _as_study(phase.field)
ports = _as_study(phase.ports)
verify_ports = _as_study(phase.verify_ports)
verify_result = _as_study(phase.verify_result)
_validate_sample = _as_study(phase._validate_sample)
_validate_seal = _as_study(phase._validate_seal)


def _blocks(plan, name):
    try:
        yield from phase._blocks(plan, name)
    except phase.BundleError as error:
        reject(error.code, error.field)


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


@_as_study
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
        return phase.build_phase_plan(
            cfg, fc, dim, domain_mm, depth, sample, stamp, fmt, accepted, hashes,
            None if source is None else doc, cancel, workers,
        )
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


@_as_study
def verify_package(plan, folder, *, expected_files=None):
    folder = Path(folder)
    if plan.phase is not None:
        return phase.verify_phase_bundle(folder, plan=plan, expected_files=expected_files)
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


@_as_study
def write_package(plan, folder, *, confirmed_warning_sha256=None, research_handoff=False,
                  research_acknowledgment_sha256=None, cancel=None):
    folder = Path(folder)
    if plan.phase is not None:
        receipt = phase.write_phase_bundle(
            plan, folder, confirmed_warning_sha256=confirmed_warning_sha256, cancel=cancel,
            research_handoff=research_handoff, research_acknowledgment_sha256=research_acknowledgment_sha256,
        )
        return dict(plan_sha256=receipt["plan_sha256"], files=receipt["files"])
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
