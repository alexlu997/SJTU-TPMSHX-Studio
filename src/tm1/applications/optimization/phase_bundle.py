"""Plan, seal and verify Route 2 phase bundles without a desktop session."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
from typing import TYPE_CHECKING, Literal, Never, NotRequired, TypedDict

import numpy as np

from tm1._version import __version__
from tm1.data_types.compute_config import ComputeConfig
from tm1.file_io.result_io import load_result_header, open_result_fields
from tm1.physical_models.continuous_field import ContinuousFieldConfig, from_decision_vector
from tm1.physical_models.tpms_geometry import _C_from_tL
from tm1.postprocess.lattice_mesh import phase_rule_text
from tm1.preprocess.grid_preview import preview_grid_config, _FACE_BY_DIR, _ALIGN_TOL_M

if TYPE_CHECKING:
    from tm1.cpp_interface._tm1_geometry import PhaseCancel
    from tm1.physical_models.tpms_phase import PhasePlan
    from tm1.postprocess.lattice_qc import ImplicitGrid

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


V2_NAMES = (
    *NAMES[:5],
    *(f"phase_{a}.csv" for a in "xyz"),
    *(f"grad_phase_{a}.csv" for a in "xyz"),
    "ntop_formula_zh.md",
    *NAMES[-2:],
)
V2_IMPLICIT_NAMES = (*V2_NAMES[:-2], "tpms_implicit.csv", *V2_NAMES[-2:])
MAX_EXPORT_POINTS = 1_000_000
PACKAGE_LIMIT = 512 << 20


@dataclass
class Plan:
    preview: dict
    mapping: dict
    provenance: dict
    fields: tuple
    controls: tuple
    phase: PhasePlan | None = None
    implicit_grid: ImplicitGrid | None = None
    card: bytes = b""


class FileRecord(TypedDict):
    name: str
    bytes: int
    sha256: str


class PhaseReceipt(TypedDict):
    plan_sha256: str
    files: list[FileRecord]
    provenance_sha256: str
    watermark: NotRequired[Literal["research_unqualified"]]
    design: NotRequired[dict]
    disclaimer_zh: NotRequired[str]


class ResultArchive(TypedDict):
    """The caller keeps these local files pinned until planning ends."""

    directory: str | Path
    case_id: str
    result_id: str
    case_dir: NotRequired[str | Path]


class AcceptedSource(TypedDict, total=False):
    archive: ResultArchive
    index: int
    original: dict
    software: dict


class BundleError(ValueError):
    """Keep the error code and field independent of the caller's protocol."""

    def __init__(self, code: str, field: str | None = None):
        self.code = code
        self.field = field
        super().__init__(code if field is None else f"{code} ({field})")


def reject(code: str = "invalid", field: str | None = None) -> Never:
    raise BundleError(code, field)


def compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def digest(value: object) -> str:
    return hashlib.sha256(compact(value).encode("utf-8")).hexdigest()


def _research_ack(plan_sha256: str) -> str:
    return digest(["research_unqualified", "phase_v2", plan_sha256])


def _read_json(path: Path) -> dict:
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("Duplicate key")
        return data

    if path.stat().st_size > 32 * 1024**2:
        reject("capacity")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    compact(data)
    return data


def _check_parents(path: Path) -> None:
    if any(p.is_symlink() or p.is_junction() for p in path.absolute().parents):
        reject("path_denied")


def _file_size(path: Path) -> int:
    if path.is_symlink() or not path.is_file():
        reject("path_denied")
    info = path.stat()
    if info.st_nlink != 1:
        reject("path_denied")
    return info.st_size


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_info(path: Path) -> FileRecord:
    return dict(name=path.name, bytes=_file_size(path), sha256=_sha256_file(path))


@contextmanager
def _stage_bundle(folder: Path, *, estimated_bytes: int = 0):
    """Publish a complete directory only after the caller checks its contents."""
    _check_parents(folder)
    if folder.exists() or folder.is_symlink() or folder.is_junction():
        reject("path_denied")
    if shutil.disk_usage(folder.parent).free < estimated_bytes:
        reject("disk_full")
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".ntop-") as tmp:
        stage = Path(tmp) / "package"
        stage.mkdir()
        yield stage
        if folder.exists() or folder.is_symlink() or folder.is_junction():
            reject("path_denied")
        stage.rename(folder)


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


def verify_result(cfg, fc, artifact, *, verified_result_sha256=None):
    case_dir, run, case_id, result_id = artifact
    path = run / "results.h5"
    head = load_result_header(path, include_model_parameters=False)
    met = _read_json(run / "metrics.json")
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
    names = ("L_field_m", "t_field_m")
    if fc is None:
        # A grid run stores the smoothed SI fields in its pinned case. It has no continuous controls.
        zones = cfg.get("zones", {})
        if not case_dir or not zones.get("enabled") or zones.get("axis") != "grid":
            reject("evidence_invalid")
        expected_fields = [saved.design_fields[name] for name in names]
    else:
        expected_fields = fc.evaluate_box(*centers)
    with open_result_fields(path) as reader:
        for name, expected in zip(names, expected_fields, strict=True):
            sel = reader.load_design_field(name)
            if (
                sel.source_result_id != result_id
                or sel.unit != "m"
                or sel.association != "cell"
                or list(sel.axes) != axes
                or tuple(sel.shape) != expected.shape
                or (not np.array_equal(sel.values, expected) if fc is None
                    else not np.allclose(sel.values * 1000, expected, rtol=1e-10, atol=1e-12))
            ):
                reject("evidence_invalid")
    return dict(
        case_id=case_id,
        result_id=result_id,
        converged=bool(head.run_status["converged"]),
        integrity="result_verified",
        result_sha256=verified_result_sha256 or _sha256_file(path),
        metrics_sha256=_sha256_file(run / "metrics.json"),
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


def _validate_sample(sample):
    optional = {"extrusion_depth_mm", "implicit_counts", "min_wall_mm"}
    if (
        not isinstance(sample, dict)
        or set(sample) - optional != {"counts", "sampling", "route"}
        or sample["route"] != "phase_v2"
        or sample["sampling"] != "boundaries"
    ):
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


def _archived_result(cfg, fc, archive: ResultArchive, hashes: dict) -> dict:
    if not {"directory", "case_id", "result_id"} <= archive.keys():
        reject("evidence_invalid")
    run = Path(archive["directory"])
    _check_parents(run / "results.h5")
    result_sha = file_info(run / "results.h5")["sha256"]
    _file_size(run / "metrics.json")
    if result_sha != hashes.get("result_sha256") or "metrics_sha256" not in hashes:
        reject("evidence_invalid")
    case_dir = None
    if archive.get("case_dir") is not None:
        from tm1.file_io.case_io import load_case_header

        case_dir = Path(archive["case_dir"])
        _check_parents(case_dir / "case.yaml")
        for name, key in (("case.yaml", "case_yaml_sha256"), ("case.h5", "case_payload_sha256")):
            actual = file_info(case_dir / name)["sha256"]
            if hashes.setdefault(key, actual) != actual:
                reject("evidence_invalid")
        load_case_header(case_dir / "case.yaml", case_dir / "case.h5")
    elif {"case_yaml_sha256", "case_payload_sha256"} & hashes.keys():
        reject("evidence_invalid")
    artifact = (case_dir, run, archive["case_id"], archive["result_id"])
    result = verify_result(cfg, fc, artifact, verified_result_sha256=result_sha)
    if result["metrics_sha256"] != hashes["metrics_sha256"]:
        reject("evidence_invalid")
    return result


def _verify_design(cfg, accepted, report, hashes):
    from tm1.applications.design.record import FORMAT as quick_format
    from .fine_check_policy import PARAMETRIC_OPTIMIZATION_FORMAT

    if report is None or not {"config_sha256", "row_sha256", "output_sha256"} <= hashes.keys():
        reject("evidence_invalid")
    kind = accepted.get("original", {}).get("kind")
    formats = {"quick": quick_format, "parametric": PARAMETRIC_OPTIMIZATION_FORMAT, "continuous": "optimization_v1"}
    if kind not in formats or report.get("format") != formats[kind]:
        reject("evidence_invalid")
    index = accepted.get("index")
    rows = report.get("rows" if kind == "quick" else "history", [])
    if type(index) is not int or not 0 <= index < len(rows) or digest(rows[index]) != hashes["row_sha256"]:
        reject("stale_source")
    row = rows[index]
    if kind == "quick":
        g = cfg["geometry"]
        if (
            report.get("partial") is not False or report.get("termination_reason") != "completed"
            or row.get("feasible") is not True
            or (accepted.get("archive") is None and (report.get("screening") is not True or cfg["zones"]["enabled"]))
            or (row.get("topology"), row.get("L_cell_mm"), row.get("t_wall_mm"))
            != (g["tpms"], g["L_cell_mm"], g["t_wall_mm"])
            or (row.get("Lx_m"), row.get("s_m"), row.get("height_m") or row.get("s_m"))
            != (g["L_dom_m"], g["H_dom_m"], g["Lz_m"])
        ):
            reject("evidence_invalid")
    else:
        if (
            report.get("status") != "completed" or row.get("status") != "completed"
            or row.get("index") != index or index not in report.get("pareto_indices", [])
        ):
            reject("evidence_invalid")
        if kind == "continuous" and (
            not cfg["zones"]["enabled"] or cfg["zones"]["axis"] != "continuous"
            or digest(cfg["zones"]["config"]) != digest(dict(report["field_spec"], x_decision=row["x_decision"]))
        ):
            reject("evidence_invalid")
    return index


def build_standalone_phase_plan(
    config: ComputeConfig | dict,
    *,
    sample: dict,
    source_kind: Literal["config", "run", "design"],
    source_hashes: Mapping[str, str],
    accepted: AcceptedSource | None = None,
    report: dict | None = None,
    cancel: PhaseCancel | None = None,
    workers: int | None = None,
) -> Plan:
    """Plan a config preview or a verified archive without a Study ID.

    The caller verifies ownership and selects the config and row from the
    frozen output manifest. For a run, supply archive IDs, its directory,
    and the result and metrics digests. Supply the config digest when the
    archive lacks a case snapshot. For a design, also bind the output,
    config and row digests to the selected report index. Only an archived
    screening row can omit result files.
    """
    _check_cancel(cancel)
    _validate_sample(sample)
    if math.prod(sample["counts"]) > MAX_EXPORT_POINTS:
        reject("point_limit")
    if source_kind not in ("config", "run", "design"):
        reject("invalid", "source_kind")
    validated = config.validate() if isinstance(config, ComputeConfig) else ComputeConfig.from_dict(config)
    cfg = validated.to_dict()
    dim, lengths, depth = domain(cfg, sample.get("extrusion_depth_mm"))
    fc = field(cfg)
    config_sha = digest(cfg)
    accepted = accepted or {}
    archive = accepted.get("archive")
    original = accepted.get("original", {})
    hashes = dict(source_hashes)
    keys = {"config_sha256"}
    if source_kind != "config":
        keys.add("output_sha256")
    if archive is not None:
        keys.update(("result_sha256", "metrics_sha256", "case_yaml_sha256", "case_payload_sha256"))
    if source_kind == "design":
        keys.update(("row_sha256", "parent_sha256", "batch_sha256", "frozen_sha256", "fine_record_sha256"))
    if (
        hashes.keys() - keys
        or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v) for v in hashes.values())
        or hashes.get("config_sha256", config_sha) != config_sha
        or (archive is not None and archive.get("case_dir") is None and "config_sha256" not in hashes)
    ):
        reject("evidence_invalid", "source_hashes")

    warnings = []
    stamp = dict(source_kind=source_kind, config_sha256=config_sha, warnings_zh=warnings)
    fmt = source_kind
    if source_kind == "design":
        index = _verify_design(cfg, accepted, report, hashes)
        fmt = report["format"]
        stamp.update(index=index, row_sha256=hashes["row_sha256"])
    elif report is not None:
        reject("invalid", "report")

    if source_kind == "config":
        if archive is not None:
            reject("invalid", "archive")
        stamp.update(integrity="config_only", source_sha256=config_sha)
        warnings.append("仅按配置预览，正式导出前须核验归档。")
    else:
        if archive is not None:
            stamp.update(_archived_result(cfg, fc, archive, hashes))
            if not stamp["converged"]:
                warnings.append("求解未收敛，仅导出几何。")
        elif source_kind == "design" and original.get("kind") == "quick":
            stamp.update(integrity="screening_verified")
            warnings.append("筛选构型，未做三维复核。开孔由选定模板生成。")
        else:
            reject("evidence_invalid", "archive")
        stamp["source_sha256"] = hashes.get("output_sha256") or hashes["result_sha256"]
    metadata = dict(original=original, software=accepted.get("software", {"version": __version__}))
    plan = build_phase_plan(
        cfg, fc, dim, lengths, depth, sample, stamp, fmt, metadata, hashes, report,
        cancel, 1 if workers is None else workers,
    )
    if source_kind == "config":
        plan.preview["checks"]["source"] = False
        plan.preview.update(export_allowed=False, preview_token=None)
        plan.preview.setdefault("reason_zh", warnings[0])
    return plan


def build_phase_plan(
    cfg: dict,
    fc: ContinuousFieldConfig,
    dim: int,
    domain: list[float],
    depth: str,
    sample: dict,
    stamp: dict,
    fmt: str,
    accepted: dict,
    hashes: dict,
    report: dict | None = None,
    cancel: PhaseCancel | None = None,
    workers: int = 1,
) -> Plan:
    """Seal a verified source. Keep one private warning list for each call."""
    from tm1.physical_models.tpms_phase import from_control_field, check_refinement, RULE, PHASE_RULE
    from tm1.postprocess.lattice_qc import quality_check, prepare_implicit
    from .ntop_formula import parameters, render, VERSION

    _check_cancel(cancel)
    stamp = deepcopy(stamp)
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
    openings = ports(cfg, domain)
    phase = from_control_field(
        fc,
        sample["counts"],
        depth_mm=domain[2] if fc.ctrl_z is None else None,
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
        domain_mm=domain,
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
        envelope_volume_mm3=math.prod(domain),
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


def csv_blocks(axes, fields, header=None):
    """Stream canonical LF records in x-fastest order."""
    shape = tuple(len(a) for a in axes)
    columns = tuple(np.asarray(a).reshape(shape) for a in fields)
    if header is not None:
        yield (header + "\n").encode("utf-8")
    fmt = ",".join(["%.17g"] * (len(axes) + len(columns))) + "\n"
    for start in range(0, columns[0].size, 32768):
        stop = min(start + 32768, columns[0].size)
        indices = np.unravel_index(np.arange(start, stop), shape, order="F")
        values = [a[i] for a, i in zip(axes, indices)] + [a[indices] for a in columns]
        for v in values:
            if not np.isfinite(v).all():
                raise ValueError("nonfinite point map")
            v[v == 0.0] = 0.0
        yield "".join(fmt % row for row in zip(*values)).encode("ascii")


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


def bind_adjoint_certification(plan, cert, *, cancel=None):
    """Seal the candidate with the original qualification of both official designs."""
    preview = plan.preview
    terms = dict(states=cert["states"], design=cert["design"], watermark=cert["watermark"], certification=cert)
    if cert["watermark"]:
        terms["disclaimer_zh"] = "研究级实验交接。设计资格未通过。仅限离线研究，禁止直接用于制造或远端建模。"
    preview.update(terms, route="phase_v2")
    if not preview["export_allowed"] or cert["states"]["handoff"] not in ("ready", "research_only"):
        preview.update(export_allowed=False, preview_token=None)
        return plan
    for doc in (plan.mapping, plan.provenance):
        doc.pop("plan_sha256")
        doc.update(terms, source_format="optimization_adjoint_v1", design_by_role=cert["design_by_role"])
    _seal(plan, cancel)
    if preview["export_allowed"] and cert["states"]["handoff"] == "research_only":
        preview["research_acknowledgment_sha256"] = _research_ack(preview["plan_sha256"])
    return plan


def _validate_adjoint_handoff(plan):
    """Keep the preview, both sealed documents and both original decisions consistent."""
    docs = plan.preview, plan.mapping, plan.provenance
    if plan.provenance.get("source_format") != "optimization_adjoint_v1":
        if any(doc.get("source_format") == "optimization_adjoint_v1"
               or doc.keys() & {"watermark", "certification", "disclaimer_zh", "design_by_role", "research_handoff"}
               or doc.get("states", {}).get("handoff") == "research_only" for doc in docs):
            reject("evidence_invalid")
        return
    cert = plan.mapping.get("certification")
    if (not isinstance(cert, dict) or not isinstance(cert.get("design_by_role"), dict)
            or plan.mapping.get("source_format") != "optimization_adjoint_v1"
            or any(compact(doc.get("design_by_role")) != compact(cert["design_by_role"])
                   for doc in (plan.mapping, plan.provenance))):
        reject("evidence_invalid")
    source = plan.mapping["source"]
    if (source != plan.provenance.get("source") or source.get("role") != "candidate"
            or source.get("integrity") != "result_verified" or source.get("converged") is not True
            or cert.get("evidence_sha256", {}).get("candidate") != plan.provenance.get("row_sha256")
            or any(source.get(k) != plan.provenance.get(k) for k in ("config_sha256", "result_sha256", "metrics_sha256"))):
        reject("evidence_invalid")
    reasons = []
    for role in ("baseline", "candidate"):
        gate = cert["design_by_role"].get(role)
        if not isinstance(gate, dict):
            reject("evidence_invalid")
        why = gate.get("reasons")
        if gate.get("eligible") is True and gate.get("status") == "eligible" and why == []:
            continue
        if (gate.get("eligible") is not False or gate.get("status") != "rejected" or not isinstance(why, list)
                or not why or not all(isinstance(s, str) and s.strip() for s in why)):
            reject("evidence_invalid")
        reasons.extend(why)
    status = "rejected" if reasons else "eligible"
    handoff = "research_only" if reasons else "ready"
    design = dict(status=status, eligible=not reasons, reasons=list(dict.fromkeys(reasons)))
    states = dict(recompute="passed", comparison="improved", physical="passed", design=status,
                  qc="warn" if plan.mapping["qc"]["warnings"] else "pass", handoff=handoff)
    watermark = "research_unqualified" if reasons else None
    terms = dict(states=states, design=design, watermark=watermark)
    if (cert.get("calibration_verified") is not True or cert.get("handoff_if_qc_passes") != handoff
            or any(compact(cert.get(k)) != compact(v) for k, v in terms.items())):
        reject("evidence_invalid")
    terms["certification"] = cert
    if reasons:
        note = plan.mapping.get("disclaimer_zh")
        if not isinstance(note, str) or not note.strip():
            reject("evidence_invalid")
        terms["disclaimer_zh"] = note
    if any(k not in doc or compact(doc[k]) != compact(value) for doc in docs for k, value in terms.items()):
        reject("evidence_invalid")
    expected = _research_ack(plan.preview["plan_sha256"]) if reasons else None
    if plan.preview.get("research_acknowledgment_sha256") != expected:
        reject("stale_source")


def _validate_seal(obj):
    if obj.phase is None or obj.mapping["source"].get("source_kind") == "config":
        reject("evidence_invalid")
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
    _validate_adjoint_handoff(obj)
    verify_ports(m["ports"], m["domain_mm"])


def verify_phase_bundle(
    folder: str | Path,
    *,
    plan: Plan,
    expected_files: Sequence[FileRecord] | None = None,
    expected_created_utc: str | None = None,
    cancel: PhaseCancel | None = None,
) -> list[FileRecord]:
    """Compare every byte with the sealed plan and return the on-disk manifest."""
    folder = Path(folder)
    _validate_seal(plan)
    _check_cancel(cancel)
    _check_parents(folder)
    names = _members(plan)
    if (
        folder.is_symlink()
        or folder.is_junction()
        or not folder.is_dir()
        or sorted(p.name for p in folder.iterdir()) != sorted(names)
    ):
        reject("evidence_invalid")
    total = sum(_file_size(folder / name) for name in names)
    if total > PACKAGE_LIMIT or total != plan.preview["estimated_bytes"]:
        reject("evidence_invalid")
    files = []
    for name in names[:-2]:
        with (folder / name).open("rb") as stream:
            for expected in _blocks(plan, name):
                _check_cancel(cancel)
                if stream.read(len(expected)) != expected:
                    reject("evidence_invalid")
            if stream.read(1):
                reject("evidence_invalid")
        files.append(file_info(folder / name))
    if digest(files) != plan.mapping["content_sha256"]:
        reject("evidence_invalid")
    try:
        created = _read_json(folder / names[-1])["created_utc"]
        if (
            not isinstance(created, str)
            or not created.endswith("Z")
            or (expected_created_utc is not None and created != expected_created_utc)
            or datetime.fromisoformat(created).isoformat(timespec="microseconds").replace("+00:00", "Z")
            != created
        ):
            reject("evidence_invalid")
    except (ValueError, KeyError, TypeError):
        reject("evidence_invalid")
    for name, expected in zip(names[-2:], _documents(plan, files, created)):
        if (folder / name).read_bytes() != expected:
            reject("evidence_invalid")
        files.append(file_info(folder / name))
    if expected_files is not None and files != list(expected_files):
        reject("evidence_invalid")
    return files


def write_phase_bundle(
    plan: Plan,
    folder: str | Path,
    *,
    confirmed_warning_sha256: str | None = None,
    research_handoff: bool = False,
    research_acknowledgment_sha256: str | None = None,
    cancel: PhaseCancel | None = None,
    created_utc: str | None = None,
) -> PhaseReceipt:
    """Write a new bundle. Reuse the original UTC for a byte-identical retry."""
    folder = Path(folder)
    _validate_seal(plan)
    if (plan.mapping.get("watermark") == "research_unqualified"
            or plan.mapping.get("states", {}).get("handoff") == "research_only"):
        expected_ack = _research_ack(plan.mapping["plan_sha256"])
        if (research_handoff is not True or research_acknowledgment_sha256 != expected_ack
                or expected_ack in (plan.mapping["plan_sha256"], confirmed_warning_sha256)):
            reject("research_ack_required")
    elif research_handoff is not False or research_acknowledgment_sha256 is not None:
        reject("invalid", "research_handoff")
    warnings = plan.mapping["warnings_zh"]
    expected = digest([plan.mapping["plan_sha256"], warnings]) if warnings else None
    if confirmed_warning_sha256 != expected or plan.preview["warning_sha256"] != expected:
        reject("invalid", "confirmed_warning_sha256")
    _check_cancel(cancel)
    with _stage_bundle(folder, estimated_bytes=plan.preview["estimated_bytes"]) as stage:
        records = []
        names = _members(plan)
        for name in names[:-2]:
            with (stage / name).open("xb") as out:
                for block in _blocks(plan, name):
                    _check_cancel(cancel)
                    out.write(block)
            records.append(file_info(stage / name))
        created = created_utc
        if created is None:
            created = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        for name, content in zip(names[-2:], _documents(plan, records, created)):
            (stage / name).write_bytes(content)
        files = verify_phase_bundle(stage, plan=plan, expected_created_utc=created, cancel=cancel)
        _check_cancel(cancel)
    receipt: PhaseReceipt = dict(
        plan_sha256=plan.preview["plan_sha256"], files=files, provenance_sha256=files[-1]["sha256"]
    )
    if plan.mapping.get("watermark") == "research_unqualified":
        receipt.update(watermark="research_unqualified", design=deepcopy(plan.mapping["design"]),
                       disclaimer_zh=plan.mapping["disclaimer_zh"])
    return receipt
