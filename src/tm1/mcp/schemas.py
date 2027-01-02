"""Generate and enforce the same closed JSON schemas at the tool boundary."""

from dataclasses import is_dataclass
import re
from typing import Literal, get_args, get_origin, get_type_hints

from tm1.applications.worker.study_protocol import SCHEMA
from tm1.data_types.compute_config import ComputeConfig
from tm1.physical_models.nu_correlations import sco2_effective_nu_config

from .protocol import InvalidParams, require


def obj(required=None, **optional):
    required = required or {}
    return dict(
        type="object",
        additionalProperties=False,
        properties={**required, **optional},
        required=list(required),
    )


def enum(*choices):
    return dict(type="string", enum=list(choices))


def array(items, low=1, high=1024):
    return dict(type="array", items=items, minItems=low, maxItems=high)


def integer(low=0, high=2**53 - 1):
    return dict(type="integer", minimum=low, maximum=high)


def nullable(value):
    return {"anyOf": [value, {"type": "null"}]}


BOOL = dict(type="boolean")
NUMBER = dict(type="number")
POSITIVE = dict(type="number", exclusiveMinimum=0)
SHA = dict(type="string", pattern="^[0-9a-f]{64}$")
ID = dict(type="string", pattern="^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
NAME = dict(type="string", minLength=1, maxLength=64, pattern=r"^[^/\\:\x00-\x1f]+$")
PROFILE = enum("legacy", "desktop_hx_v1")
GRID = array(integer(1), 3, 3)
SPECS = dict(
    I=integer(), N=integer(1), P=POSITIVE, F=NUMBER, B=BOOL, Name=NAME, Grid=GRID, Range=array(NUMBER, 2, 2)
)


def study(spec):
    if isinstance(spec, dict):
        if "@kind" in spec:
            return dict(oneOf=[study({"kind": "=" + k, **v}) for k, v in spec["@kind"].items()])
        return obj(
            {k: study(v) for k, v in spec.items() if not k.endswith("?")},
            **{k[:-1]: study(v) for k, v in spec.items() if k.endswith("?")},
        )
    if spec in SPECS:
        return SPECS[spec]
    if spec in SCHEMA:
        return study(SCHEMA[spec])
    if spec.endswith("?"):
        return nullable(study(spec[:-1]))
    if spec.endswith("[]"):
        return array(study(spec[:-2]))
    if spec.startswith("Map:"):
        return dict(
            obj(), minProperties=1, maxProperties=4, patternProperties={NAME["pattern"]: study(spec[4:])}
        )
    if spec.startswith("="):
        return enum(spec[1:])
    if "|" in spec:
        return enum(*spec.split("|"))
    raise ValueError("Unknown Study type")


def compute(typ):
    if is_dataclass(typ):
        props = {}
        for key, hint in get_type_hints(typ).items():
            if key == "config":
                props[key] = nullable(study(dict(SCHEMA["FieldSpec"], x_decision="F[]")))
            elif key == "grid":
                cell = obj(
                    dict(x0=NUMBER, x1=NUMBER, y0=NUMBER, y1=NUMBER),
                    L_cell_mm=POSITIVE, t_wall_mm=POSITIVE, L=POSITIVE, t=POSITIVE,
                )
                props[key] = nullable(obj(dict(cells=array(cell))))
            elif key == "pareto_x_decision":
                props[key] = nullable(array(NUMBER))
            else:
                props[key] = compute(hint)
        return obj(**props)
    if get_origin(typ) is Literal:
        return enum(*get_args(typ))
    if get_origin(typ) is tuple:
        return array(integer())
    if type(None) in get_args(typ):
        return nullable(compute(get_args(typ)[0]))
    return {
        int: integer(-(2**53) + 1),
        str: dict(type="string", maxLength=2048, pattern=r"^[^\\/\x00-\x1f]*$"),
        float: NUMBER,
        bool: BOOL,
    }[typ]


CONFIG = compute(ComputeConfig)
# The approved calibration text includes references with slash characters.
for _key in ("source", "applicability", "parameter_version"):
    CONFIG["properties"]["sco2_nu"]["properties"][_key] = enum("", getattr(sco2_effective_nu_config(), _key))
C = {"$ref": "#/$defs/config"}
REF = obj(dict(job_id=ID, output_sha256=SHA))
DESIGN = obj(
    dict(study=REF, index=integer(), row_sha256=SHA),
    condition_id=NAME,
    grid=enum("coarse", "fine"),
    variant=dict(
        enum("raw", "rounded", "field"),
        description="参数化粗网格默认优先取整，有原始证据时可选 raw。精网格仅支持 rounded。连续场仅支持 field。",
    ),
)
ARCHIVE = dict(oneOf=[obj(dict(run=REF)), obj(dict(design=DESIGN))])
SOURCE = dict(oneOf=[*ARCHIVE["oneOf"], obj(dict(config=C))])
VTR = obj(
    format=enum("vtr"),
    compression=enum("none", "zlib"),
    fields=array(study("VolumeField"), 1, len(SCHEMA["VolumeField"].split("|"))),
)
PHASE = study(dict(SCHEMA["Sample"]["@route?"]["phase_v2"], route="=phase_v2"))
CSV = obj(dict(counts=array(integer(2), 2, 3)), sampling=enum("boundaries"))
SAMPLE = dict(oneOf=[PHASE, CSV])
BASE = dict(config=C, profile=PROFILE)
POINT = dict(topology=study("Topo"), L_cell_mm=POSITIVE, t_wall_mm=POSITIVE, k_s_W_mK=POSITIVE)
TIMEOUTS = {"optimize_start": 7200, "optimize_resume": 7200, "ntop_check": 120}
LIMITS = dict(
    request_bytes=1 << 20,
    response_bytes=512 << 10,
    projection_bytes=128 << 10,
    cells=500000,
    axis=2048,
    conditions=4,
    decision_variables=1024,
    solves=512,
    cell_solves=32000000,
    sample_points=1000000,
    qc_voxels=64000000,
    qc_seconds=60,
    heavy=1,
    queued=0,
    queries=4,
    jobs=256,
    root_bytes=16 << 30,
    job_bytes=4 << 30,
    free_bytes=2 << 30,
    reserve_bytes=32 << 20,
)
RECEIPT = "job_id request_id state last_seq supported_actions deadline_utc"
AFTER_SEQ_USAGE = "after_seq 仅用于 events（默认分区）。其他分区请使用 cursor 翻页。"
DRY = ("admissible normalized_sha256 cells solves cell_solves estimated_peak_bytes requires limits approval_sha256"
       " solves_bound cell_solves_bound grid")
PUBLIC_FIELDS = {
    "capabilities": "server_version protocol engine_version native profiles bo ntop_mode schemas limits tools adjoint paraview_export",
    "validate_config": "valid dimension grid config_sha256 errors warnings evidence",
    "preview_grid": "counts grid_kind nonuniform issues dimension domain_m ports mesh_risk suggested_grid",
    "tpms_point": (
        "porosity_frac porosity_A_frac porosity_B_frac a_s_1_m D_h_m K_ss_W_mK Re Nu K_df_m2 "
        "cF_df_1_m dP_per_L_Pa_m H_sf_W_m2K K_ff_W_mK rho_kg_m3 mu_Pa_s k_f_W_mK re_window "
        "calibration_evidence"
    ),
    "job_control": RECEIPT + " accepted",
    "job_status": RECEIPT
    + " kind progress timings events artifacts summary error output_sha256 next quality metrics pareto trace watermark last_committed_seq",
    "ntop_recover": RECEIPT + " " + DRY + " code pending allowed_actions delivery_state",
}


def output(name):
    fields = PUBLIC_FIELDS.get(name, RECEIPT + " " + DRY)
    data = obj(**{key: {} for key in fields.split()})
    error = obj(dict(code=NAME, retryable=BOOL, diagnostic_id=dict(type="string")), job_id=ID, field=NAME)
    if name == "job_status":
        error["properties"]["message_zh"] = enum(AFTER_SEQ_USAGE)
    return obj(
        {"schema": enum("tm1.mcp/1"), "ok": BOOL},
        warnings=array(obj(dict(code=NAME, message_zh=dict(type="string")), field=NAME), 0),
        data=data,
        error=error,
    )


def catalog(mode):
    tools = {}

    def add(name, description, required, *, job=False, **optional):
        if job:
            required = dict(request_id=ID, **required)
            optional.update(
                dry_run=BOOL, timeout_s=integer(1, TIMEOUTS.get(name, 1800)), wait_s=integer(0, 5)
            )
        schema = obj(required, **optional)
        if name in {
            "validate_config",
            "preview_grid",
            "simulate",
            "optimize_start",
            "study_load_design",
            "lattice_qc",
            "export_ntop_bundle",
        }:
            schema["$defs"] = dict(config=CONFIG)
        key = "tm1_" + name
        tools[key] = dict(name=key, description=description, inputSchema=schema, outputSchema=output(name))
        return schema

    add("capabilities", "读取本会话的求解能力、工具和限额。", {})
    add("validate_config", "校验配置并执行求解前检查。", BASE)
    add("preview_grid", "预览网格、端口和可选网格建议。", BASE, suggest=BOOL)
    point = add(
        "tpms_point",
        "计算单点几何或带流体的性能。",
        POINT,
        geometry_model=enum("tpms", "co2"),
        u_mps=POSITIVE,
        T_in_K=POSITIVE,
        P_in_Pa=POSITIVE,
        fluid=study("Fluid"),
        sco2_nu=CONFIG["properties"]["sco2_nu"],
        co2_geometry=BOOL,
        df_mode=CONFIG["properties"]["df_mode"],
        profile=PROFILE,
    )
    point["oneOf"] = [
        dict(required=["geometry_model"]),
        dict(required=[k for k in point["properties"] if k != "geometry_model"]),
    ]
    status = add(
        "job_status",
        "按作业编号或请求编号分页读取进度与证据。trace 只含已提交的伴随代理步，按固定水位用 cursor 翻页。",
        {},
        job_id=ID,
        request_id=ID,
        section=enum("events", "pareto", "quality", "metrics", "trace"),
        after_seq=dict(integer(), description=AFTER_SEQ_USAGE),
        limit=integer(1, 20),
        cursor=NAME,
    )
    status["oneOf"] = [dict(required=[k]) for k in ("job_id", "request_id")]
    add("job_control", "暂停或取消已受理的作业。", dict(job_id=ID, action=enum("pause", "cancel")))
    sim = add(
        "simulate",
        "求解新算例或从已核验的检查点恢复。",
        {},
        job=True,
        **BASE,
        checkpoint_interval_s=POSITIVE,
        resume=REF,
    )
    sim["oneOf"] = [dict(required=list(BASE)), dict(required=["resume"])]
    quick = add(
        "design_multi_fidelity",
        "按解析筛选、粗网调整和可选细网复核设计。",
        dict(
            cases=array(study("QuickRow"), 1, 4),
            mode=enum("auto", "fixed"),
            arrangement=study("Arrangement"),
            port_template=study("Template"),
            coarse_grid=GRID,
            top_k=integer(1, 8),
            resize_iterations=integer(0, 4),
            fine_check=BOOL,
            df_mode=CONFIG["properties"]["df_mode"],
        ),
        job=True,
        nodes=study("Nodes"),
        cell=study("Cell"),
        fine_grid=GRID,
        max_fine_checks=integer(1, 4),
        height_m=POSITIVE,
        max_span_m=POSITIVE,
        max_length_m=POSITIVE,
    )
    quick["oneOf"] = [dict(required=[k]) for k in ("nodes", "cell")]
    opt = add(
        "optimize_start",
        "启动参数、连续场或三维伴随优化。基础环境支持 Sobol 和伴随。伴随使用 desktop_hx_v1，禁止基准超限。",
        dict(
            **BASE,
            kind=enum("parametric", "continuous", "adjoint"),
            topology=study("Topo"),
        ),
        job=True,
        conditions=nullable(array(study("Cond"), 1, 4)),
        search=study("Search"),
        parametric_space=study("Space"),
        parametric_requirements=study("Requirements"),
        field_spec=study("FieldSpec"),
        objective_mode=enum("pareto_q_dp", "min_mass"),
        mass_requirements=nullable(study("Mass")),
        smoothness=study("Smoothness"),
        adjoint=study("AdjointConfig"),
    )
    def branch(kind, required, *optional):
        keys = [*opt["required"], *required]
        fields = {k: opt["properties"][k] for k in keys}
        fields["kind"] = enum(kind)
        return obj(fields, **{k: opt["properties"][k] for k in (*optional, "dry_run", "timeout_s", "wait_s")})

    opt["oneOf"] = [
        branch("parametric", ["conditions", "search", "parametric_space", "parametric_requirements"]),
        branch("continuous", ["conditions", "search", "field_spec", "objective_mode"], "mass_requirements", "smoothness"),
        branch("adjoint", ["field_spec", "smoothness", "adjoint"]),
    ]
    add("optimize_resume", "从已核验的研究恢复优化。", dict(study=REF), job=True)
    add(
        "fine_check",
        "在新目录复核已选方案。",
        dict(study=REF, mode=enum("single", "auto"), expected_revision=integer()),
        job=True,
        design_index=integer(),
        row_sha256=SHA,
        fine_grid=GRID,
        k_fine=integer(1, 4),
        max_extra_after_flips=integer(0, 4),
    )
    add("study_load_design", "核验归档并载入指定设计。", dict(design=DESIGN, current_config=C), job=True)
    add(
        "export_paraview",
        "从已封存的正式结果或设计向工作区写出 VTR。仅返回摘要，诊断件不得用于放行。",
        dict(source=ARCHIVE),
        job=True,
        options=VTR,
    )
    add("lattice_qc", "执行连续场几何检查并返回质量证据。", dict(source=SOURCE, sample=PHASE), job=True)
    add(
        "export_ntop_bundle",
        "预览或写入相位包或旧版 CSV 归档。研究级仅限离线 phase_v2，须由用户独立确认研究限制和警告，"
        "并由宿主批准写出。模型禁止自行确认或转发。",
        dict(op=enum("preview", "write"), route=enum("csv_v1", "phase_v2"), source=SOURCE, sample=SAMPLE),
        job=True,
        plan_sha256=SHA,
        confirmed_warning_sha256=SHA,
        research_handoff=BOOL,
        research_acknowledgment_sha256=SHA,
    )
    if mode != "none":
        add(
            "ntop_check",
            "检查已封相位包和宿主建模环境。",
            dict(bundle=REF, stage=enum("phase_ntop", "shell_ntop"), include_implicit=BOOL),
            job=True,
            t_shell_mm=POSITIVE,
        )
        add(
            "ntop_build",
            "经宿主单独批准后执行建模。",
            dict(bundle=REF, check_id=ID, execution_sha256=SHA),
            job=True,
            confirmed_warning_sha256=SHA,
            confirmed_transfer_sha256=SHA,
        )
        recover = add(
            "ntop_recover",
            "只读核对原请求，或经宿主批准取回或撤销原作业。",
            dict(original_request_id=ID, action=enum("inspect", "fetch", "cancel")),
            job=True,
        )
        recover["required"].remove("request_id")
        recover["oneOf"] = [
            dict(properties=dict(action=enum("inspect"))),
            dict(properties=dict(action=enum("fetch", "cancel")), required=["request_id"]),
        ]
    return tools


def validate(value, schema):
    """Check only keywords that the generator emits."""
    if "$ref" in schema:
        return validate(value, CONFIG)
    for name in ("anyOf", "oneOf"):
        if name in schema:
            matches = 0
            for branch in schema[name]:
                try:
                    validate(value, branch)
                except InvalidParams:
                    continue
                matches += 1
            require(matches == 1 if name == "oneOf" else matches > 0)
    typ = schema.get("type")
    if typ == "object" or "properties" in schema or "required" in schema:
        require(isinstance(value, dict) and set(schema.get("required", [])) <= value.keys())
        require(schema.get("minProperties", 0) <= len(value) <= schema.get("maxProperties", 65536))
        for key, item in value.items():
            props = schema.get("properties", {})
            if key in props:
                validate(item, props[key])
            elif "patternProperties" in schema:
                validate(key, NAME)
                validate(item, next(iter(schema["patternProperties"].values())))
            else:
                require(schema.get("additionalProperties", True))
    elif typ == "array":
        require(isinstance(value, list) and schema["minItems"] <= len(value) <= schema["maxItems"])
        for item in value:
            validate(item, schema["items"])
    elif typ == "string":
        require(
            isinstance(value, str)
            and schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 65536)
        )
        if "enum" in schema:
            require(value in schema["enum"])
        if "pattern" in schema:
            require(re.fullmatch(schema["pattern"], value))
    elif typ in ("number", "integer"):
        require(type(value) in (int, float) and (typ == "number" or type(value) is int))
        if "exclusiveMinimum" in schema:
            require(value > schema["exclusiveMinimum"])
        if "minimum" in schema:
            require(schema["minimum"] <= value <= schema["maximum"])
    elif typ == "boolean":
        require(type(value) is bool)
    elif typ == "null":
        require(value is None)
